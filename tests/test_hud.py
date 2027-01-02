"""Unit and integration tests for the headless Thermalright Trofeo Vision 9.16" USB LCD HUD."""

from __future__ import annotations

import struct
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from typer.testing import CliRunner

from vibefab.cli import app as cli_app
from vibefab.config import FactoryConfig, HudConfig
from vibefab.hud.collector import (
    HttpHudCollector,
    HudActiveRun,
    HudGpuStats,
    HudRecentRun,
    HudSnapshot,
    LocalHudCollector,
    RuntimeHudCollector,
    snapshot_from_payloads,
)
from vibefab.hud.renderer import HudRenderer
from vibefab.hud.service import (
    HudRuntimeOptions,
    HudService,
    render_systemd_unit,
    render_udev_rules,
)
from vibefab.hud.trofeo_usb import (
    CHUNK_DATA_SIZE,
    CHUNK_SIZE,
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    HANDSHAKE_PAYLOAD,
    HANDSHAKE_READ_SIZE,
    MAX_FRAME_BYTES,
    TROFEO_PID_LY,
    TROFEO_PID_LY1,
    TROFEO_VENDOR_ID,
    TrofeoError,
    TrofeoHandshakeError,
    TrofeoLcdDriver,
    build_ly_chunks,
    encode_jpeg_for_panel,
    parse_handshake_response,
)
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.server import create_app

# Real captured Trofeo Vision handshake replies from hardware reports.
_REAL_REPLY_9_16_SUB3 = bytes.fromhex(
    "03ff0000000000000100000000000000c5c493e00100020080070000e001000032"
    "000000000000000000000012000000"
).ljust(HANDSHAKE_READ_SIZE, b"\x00")

_REAL_REPLY_9_16_SUB5 = bytes.fromhex(
    "03ff00000000000001000000000000004360669702000400800700005702000032"
    "000000000000000200000089000000"
).ljust(HANDSHAKE_READ_SIZE, b"\x00")

_REAL_REPLY_11_3 = bytes.fromhex(
    "03ff00000000000001000000000000002b8a76420500010080070000e001000041"
    "000000000000000000000028000000"
).ljust(HANDSHAKE_READ_SIZE, b"\x00")


class FakeBulkTransport:
    """In-memory USB bulk transport double for protocol & driver tests."""

    def __init__(
        self,
        *,
        vid: int = TROFEO_VENDOR_ID,
        pid: int = TROFEO_PID_LY,
        handshake_reply: bytes = _REAL_REPLY_9_16_SUB3,
        fail_once_on_write_index: int | None = None,
    ) -> None:
        self._vid = vid
        self._pid = pid
        self._handshake_reply = handshake_reply
        self._fail_once_on_write_index = fail_once_on_write_index
        self._fault_injected = False
        self.opened = False
        self.open_count = 0
        self.close_count = 0
        self.writes: list[bytes] = []
        self.reads: list[int] = []
        self._handshake_read_pending = False

    @property
    def vid(self) -> int:
        return self._vid

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def ep_out(self) -> int:
        return 0x09 if self._pid == TROFEO_PID_LY else 0x02

    @property
    def ep_in(self) -> int:
        return 0x81

    def open(self) -> None:
        self.opened = True
        self.open_count += 1
        self._handshake_read_pending = True

    def close(self) -> None:
        self.opened = False
        self.close_count += 1

    def write(self, data: bytes, timeout_ms: int = 5000) -> int:
        if not self.opened:
            raise TrofeoError("Transport closed")
        if (
            self._fail_once_on_write_index is not None
            and not self._fault_injected
            and len(self.writes) == self._fail_once_on_write_index
        ):
            self._fault_injected = True
            raise TrofeoError("Simulated transient USB disconnect")
        self.writes.append(bytes(data))
        return len(data)

    def read(self, size: int, timeout_ms: int = 1000) -> bytes:
        if not self.opened:
            raise TrofeoError("Transport closed")
        self.reads.append(size)
        if self._handshake_read_pending:
            self._handshake_read_pending = False
            return self._handshake_reply[:size]
        return b"\x00" * size


# ---------------------------------------------------------------------------
# 1. LY / LY1 USB Wire Protocol Tests
# ---------------------------------------------------------------------------


def test_parse_real_trofeo_handshakes() -> None:
    hs3 = parse_handshake_response(_REAL_REPLY_9_16_SUB3, pid=TROFEO_PID_LY)
    assert hs3.pm == 65
    assert hs3.sub == 3
    assert hs3.resolution == (1920, 462)
    assert hs3.device_id == "c5c493e0"
    assert hs3.variant == "LY"

    hs5 = parse_handshake_response(_REAL_REPLY_9_16_SUB5, pid=TROFEO_PID_LY)
    assert hs5.pm == 65
    assert hs5.sub == 5
    assert hs5.resolution == (1920, 462)

    hs11 = parse_handshake_response(_REAL_REPLY_11_3, pid=TROFEO_PID_LY)
    assert hs11.pm == 69
    assert hs11.sub == 2
    assert hs11.resolution == (1920, 440)


def test_parse_ly1_handshake_and_invalid_reply() -> None:
    ly1_reply = bytearray(HANDSHAKE_READ_SIZE)
    ly1_reply[0] = 0x03
    ly1_reply[1] = 0xFF
    ly1_reply[8] = 0x01
    ly1_reply[16:20] = bytes.fromhex("deadbeef")
    ly1_reply[20] = 16  # 49 + 16 = 65
    ly1_reply[22] = 4

    hs = parse_handshake_response(bytes(ly1_reply), pid=TROFEO_PID_LY1)
    assert hs.variant == "LY1"
    assert hs.pm == 65
    assert hs.sub == 4
    assert hs.resolution == (1920, 462)
    assert hs.device_id == "deadbeef"

    with pytest.raises(TrofeoHandshakeError):
        parse_handshake_response(b"\x00" * 512, pid=TROFEO_PID_LY)


def test_build_ly_chunks_exact_multiple_of_496_and_padding() -> None:
    # Exact multiple of 496 bytes must still emit +1 terminator chunk with len=0
    payload = bytes(range(256)) * 4  # 1024 bytes; let's test exact 992 = 2 * 496
    exact = payload[: CHUNK_DATA_SIZE * 2]
    framed = build_ly_chunks(exact, pid=TROFEO_PID_LY)

    # num_chunks = 992 // 496 + 1 = 3 -> padded up to multiple of 4 => 4 * 512 = 2048 bytes
    assert len(framed) == 4 * CHUNK_SIZE

    # Chunk 0 header check
    assert framed[0] == 0x01
    assert framed[1] == 0xFF
    assert struct.unpack_from("<I", framed, 2)[0] == len(exact)
    assert struct.unpack_from("<H", framed, 6)[0] == CHUNK_DATA_SIZE
    assert framed[8] == 1
    assert struct.unpack_from("<H", framed, 9)[0] == 3
    assert struct.unpack_from("<H", framed, 11)[0] == 0
    assert framed[16 : 16 + CHUNK_DATA_SIZE] == exact[:CHUNK_DATA_SIZE]

    # Chunk 2 (terminator) has data_len == 0
    c2 = 2 * CHUNK_SIZE
    assert struct.unpack_from("<H", framed, c2 + 6)[0] == 0
    assert struct.unpack_from("<H", framed, c2 + 11)[0] == 2

    # Chunk 3 is zero padding
    assert framed[3 * CHUNK_SIZE :] == b"\x00" * CHUNK_SIZE


def test_build_ly1_chunks_no_multiple_of_4_padding() -> None:
    payload = b"A" * 600  # num_chunks = 600 // 496 + 1 = 2
    framed = build_ly_chunks(payload, pid=TROFEO_PID_LY1)
    assert len(framed) == 2 * CHUNK_SIZE
    assert framed[8] == 2  # LY1 chunk command byte
    assert struct.unpack_from("<H", framed, CHUNK_SIZE + 6)[0] == 600 - CHUNK_DATA_SIZE


def test_build_ly_chunks_rejects_empty_and_oversized() -> None:
    with pytest.raises(ValueError, match="empty"):
        build_ly_chunks(b"")
    with pytest.raises(ValueError, match="exceeds"):
        build_ly_chunks(b"x" * (MAX_FRAME_BYTES + 1))


def test_driver_connect_and_burst_writes() -> None:
    transport = FakeBulkTransport(pid=TROFEO_PID_LY)
    driver = TrofeoLcdDriver(transport)

    hs = driver.connect()
    assert driver.connected
    assert hs.resolution == (1920, 462)
    assert transport.writes[0] == HANDSHAKE_PAYLOAD

    # Build a 5000-byte fake JPEG: num_chunks = 5000 // 496 + 1 = 11 -> padded to 12 chunks = 6144 bytes
    # Burst sizes on LY: 4096 + 2048
    ack_ms = driver.send_jpeg(b"\xff\xd8" + b"\x42" * 4996 + b"\xff\xd9")
    assert ack_ms >= 0.0
    assert driver.frames_sent == 1
    frame_writes = transport.writes[1:]
    assert [len(w) for w in frame_writes] == [4096, 2048]
    assert transport.reads[-1] == HANDSHAKE_READ_SIZE

    driver.close()
    assert not driver.connected
    assert transport.close_count == 1


def test_encode_jpeg_for_panel_rotation_brightness_and_ceiling() -> None:
    img = Image.new("RGB", (DEFAULT_WIDTH, DEFAULT_HEIGHT), (20, 40, 80))

    raw = encode_jpeg_for_panel(img, quality=85, rotate=0, brightness=1.0)
    assert raw.startswith(b"\xff\xd8")
    assert raw.endswith(b"\xff\xd9")
    assert len(raw) < MAX_FRAME_BYTES

    rot180 = encode_jpeg_for_panel(img, quality=85, rotate=180, brightness=0.5)
    assert rot180.startswith(b"\xff\xd8")

    # Tight ceiling triggers adaptive quality reduction without failing
    noisy = Image.effect_noise((DEFAULT_WIDTH, DEFAULT_HEIGHT), 40).convert("RGB")
    compressed = encode_jpeg_for_panel(noisy, quality=95, max_bytes=350_000)
    assert len(compressed) <= 350_000


# ---------------------------------------------------------------------------
# 2. Telemetry Collector & Pillow Renderer Tests
# ---------------------------------------------------------------------------


def _sample_active_snapshot(*, parallel: bool = False, dual_gpu: bool = False) -> HudSnapshot:
    runs = [
        HudActiveRun(
            run_id="run-101",
            issue_number=142,
            issue_title="Implement Trofeo Vision 9.16 USB LCD HUD for headless Ubuntu Server",
            current_phase="build",
            current_action="Writing unit tests for LY bulk USB chunk framing",
            current_step=4,
            max_steps=8,
            active_model="qwen3-coder-30b",
            active_tier="local",
            rework_cycles=0,
            max_rework_cycles=3,
            total_tokens=18_420,
            estimated_cost_usd=0.0,
            current_tps=64.3,
            avg_tps=58.7,
            streaming_state="generating",
            started_at=datetime.now(UTC).isoformat(),
            completed_phases=("plan",),
        )
    ]
    if parallel:
        runs.append(
            HudActiveRun(
                run_id="run-102",
                issue_number=145,
                issue_title="Add GPU temperature thermal alert badge to factory health",
                current_phase="verify",
                current_action="Running pytest tests/test_system_stats.py",
                current_step=6,
                max_steps=8,
                active_model="qwen3-coder-30b",
                active_tier="local",
                total_tokens=11_200,
                current_tps=52.1,
                avg_tps=49.5,
                started_at=datetime.now(UTC).isoformat(),
                completed_phases=("plan", "build"),
            )
        )

    gpus = [
        HudGpuStats(
            id="nvidia:0",
            name="NVIDIA GeForce RTX 4090",
            vendor="nvidia",
            utilization_percent=84.0,
            temperature_c=71.0,
            memory_used_mb=18944.0,
            memory_total_mb=24576.0,
            vram_percent=77.1,
            power_draw_w=312.0,
            power_limit_w=450.0,
            fan_speed_percent=64.0,
            clock_mhz=2520.0,
            history=(42.0, 58.0, 74.0, 81.0, 86.0, 84.0),
        )
    ]
    if dual_gpu:
        gpus.append(
            HudGpuStats(
                id="nvidia:1",
                name="NVIDIA GeForce RTX 3090",
                vendor="nvidia",
                utilization_percent=61.0,
                temperature_c=65.0,
                memory_used_mb=14336.0,
                memory_total_mb=24576.0,
                vram_percent=58.3,
                power_draw_w=245.0,
                power_limit_w=350.0,
                history=(30.0, 44.0, 61.0),
            )
        )

    return HudSnapshot(
        collected_at=datetime.now(UTC).isoformat(),
        source_mode="runtime",
        factory_online=True,
        target_repo="zmad5306/SoftwareFactory",
        active_profile="local",
        worker_state="running",
        daemon_running=True,
        max_parallel=2,
        health_status="healthy",
        active_runs=tuple(runs),
        recent_runs=(
            HudRecentRun(
                run_id="run-099",
                issue_number=139,
                issue_title="Optimize parallel sandbox dependency caching",
                final_status="merged",
                pr_number=210,
                total_tokens=22_400,
                avg_tps=61.2,
            ),
            HudRecentRun(
                run_id="run-098",
                issue_number=138,
                issue_title="Fix SSE reconnect backoff on dashboard reload",
                final_status="ready_for_merge",
                pr_number=208,
                total_tokens=15_100,
                avg_tps=57.8,
            ),
            HudRecentRun(
                run_id="run-097",
                issue_number=136,
                issue_title="Handle custom Dockerfile missing libusb headers",
                final_status="blocked",
                total_tokens=9_800,
                avg_tps=54.0,
            ),
        ),
        ready_count=5,
        in_progress_count=len(runs),
        review_count=2,
        blocked_count=1,
        done_count=24,
        open_pr_count=3,
        delivered_count=24,
        success_rate_pct=92.3,
        avg_tps=59.4,
        local_share_pct=88.5,
        actual_cost_usd=1.42,
        net_savings_usd=38.75,
        hostname="factory-srv-01",
        uptime_seconds=412_380.0,
        cpu_usage_percent=46.0,
        cpu_temp_c=59.0,
        cpu_freq_mhz=4350.0,
        cpu_cores=32,
        cpu_load_avg=(2.41, 2.18, 1.95),
        cpu_history=(25.0, 34.0, 48.0, 52.0, 44.0, 46.0),
        mem_used_bytes=42 * 1024**3,
        mem_total_bytes=64 * 1024**3,
        mem_usage_percent=65.6,
        mem_history=(60.0, 62.0, 64.0, 65.6),
        disk_usage_percent=38.4,
        gpus=tuple(gpus),
    )


@pytest.mark.parametrize("layout", ["cockpit", "pipeline", "queue", "thermals", "compact"])
def test_renderer_produces_valid_1920x462_frame_under_firmware_limit(layout: str) -> None:
    from vibefab.hud.renderer import JumbotronIndicator

    snap = _sample_active_snapshot()
    renderer = HudRenderer(width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT, layout=layout)
    jb = JumbotronIndicator(view_name=layout, view_index=1, total_views=4, progress=0.5)
    img = renderer.render(snap, jumbotron=jb)
    assert img.size == (1920, 462)
    assert img.mode == "RGB"

    jpeg_bytes = encode_jpeg_for_panel(img, quality=85)
    assert len(jpeg_bytes) < MAX_FRAME_BYTES


def test_renderer_handles_parallel_idle_offline_and_custom_dimensions() -> None:
    renderer_480 = HudRenderer(width=1920, height=480, layout="cockpit")
    img_parallel = renderer_480.render(_sample_active_snapshot(parallel=True, dual_gpu=True))
    assert img_parallel.size == (1920, 480)

    idle_snap = snapshot_from_payloads(source_mode="local", factory_online=False)
    for view in ("cockpit", "pipeline", "queue", "thermals", "compact"):
        img_offline = HudRenderer(layout=view).render(idle_snap)
        assert img_offline.size == (1920, 462)


def test_runtime_and_http_offline_and_local_collectors() -> None:
    demo_rt = create_demo_runtime()
    try:
        rt_col = RuntimeHudCollector(demo_rt)
        snap = rt_col.collect()
        assert snap.source_mode == "demo"
        assert snap.factory_online is True
        assert snap.target_repo == demo_rt.config.target_repo
    finally:
        demo_rt.close()

    # HTTP collector gracefully falls back to local hardware metrics when server is down.
    http_col = HttpHudCollector("http://127.0.0.1:1", timeout_seconds=0.1)
    try:
        offline_snap = http_col.collect()
        assert offline_snap.source_mode == "http"
        assert offline_snap.factory_online is False
        assert offline_snap.worker_state == "offline"
        assert offline_snap.hostname != ""
    finally:
        http_col.close()

    local_col = LocalHudCollector(None)
    local_snap = local_col.collect()
    assert local_snap.source_mode == "local"
    assert local_snap.hostname != ""


# ---------------------------------------------------------------------------
# 3. HudService Streaming, Jumbotron Cycling, Keepalive, Reconnect & Setup
# ---------------------------------------------------------------------------


def test_hud_service_jumbotron_cycles_and_supports_manual_control() -> None:
    from vibefab.hud.service import normalize_jumbotron_views

    assert normalize_jumbotron_views(["all"]) == (
        "cockpit",
        "pipeline",
        "queue",
        "thermals",
        "compact",
    )

    snap = _sample_active_snapshot()

    class StaticSource:
        def collect(self) -> HudSnapshot:
            return snap

    opts = HudRuntimeOptions(
        layout="jumbotron",
        jumbotron_views=("cockpit", "pipeline", "thermals"),
        jumbotron_interval_seconds=10.0,
        dry_run=True,
    )
    service = HudService(StaticSource(), options=opts)
    t0 = service._view_switched_mono

    service.render_once(now_mono=t0 + 1.0)
    assert service.get_status()["active_view"] == "cockpit"
    assert service.get_status()["jumbotron_enabled"] is True

    # Advancing clock past interval rotates to next view deterministically
    service.render_once(now_mono=t0 + 11.0)
    assert service.get_status()["active_view"] == "pipeline"

    service.render_once(now_mono=t0 + 21.0)
    assert service.get_status()["active_view"] == "thermals"

    # Manual next_view wraps back to cockpit
    assert service.next_view() == "cockpit"

    # Pinning a single view disables cycling until re-enabled via "jumbotron"
    assert service.set_view("queue") == "queue"
    assert service.get_status()["jumbotron_enabled"] is False
    assert service.get_status()["active_view"] == "queue"

    service.set_view("jumbotron")
    assert service.get_status()["jumbotron_enabled"] is True


def test_hud_service_streams_frames_and_recovers_after_usb_error(tmp_path: Path) -> None:
    snap = _sample_active_snapshot()

    class StaticSource:
        def collect(self) -> HudSnapshot:
            return snap

    # Inject a single transient USB error during the first frame; service must reconnect and recover.
    transport = FakeBulkTransport(pid=TROFEO_PID_LY, fail_once_on_write_index=2)
    driver = TrofeoLcdDriver(transport)
    preview_path = tmp_path / "live-preview.png"

    opts = HudRuntimeOptions(
        fps=5.0,
        keepalive_seconds=0.25,
        preview_out=preview_path,
        reconnect_initial_seconds=0.1,
        reconnect_max_seconds=0.2,
    )
    service = HudService(StaticSource(), options=opts, driver=driver)
    service.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st = service.get_status()
            if st["frames_sent"] >= 1 and preview_path.is_file():
                break
            time.sleep(0.05)

        st = service.get_status()
        assert st["running"] is True
        assert st["frames_rendered"] >= 1
        assert st["frames_sent"] >= 1
        assert transport.open_count >= 2
        assert st["device_usb_id"] == "0416:5408"
        assert preview_path.is_file()
        assert preview_path.read_bytes().startswith(b"\x89PNG")
    finally:
        service.stop()

    assert service.is_running is False


def test_linux_udev_and_systemd_generators() -> None:
    udev = render_udev_rules()
    assert 'ATTR{idVendor}=="0416"' in udev
    assert 'ATTR{idProduct}=="5408"' in udev
    assert 'ATTR{idProduct}=="5409"' in udev
    assert 'MODE="0666"' in udev

    unit = render_systemd_unit(
        user="factory",
        vibefab_bin="/usr/local/bin/vibefab",
        api_url="http://127.0.0.1:8420",
        rotate=180,
        layout="jumbotron",
        views="cockpit,thermals",
        cycle_seconds=8.0,
        brightness=0.8,
    )
    assert "User=factory" in unit
    assert "/usr/local/bin/vibefab hud run --api-url http://127.0.0.1:8420" in unit
    assert "--rotate 180" in unit
    assert "--views cockpit,thermals" in unit
    assert "--cycle-seconds 8.0" in unit
    assert "--brightness 0.80" in unit
    assert "WantedBy=multi-user.target" in unit


# ---------------------------------------------------------------------------
# 4. Config, FastAPI Endpoints & CLI Tests
# ---------------------------------------------------------------------------


def test_hud_config_defaults_in_factory_config() -> None:
    cfg = FactoryConfig(target_repo="owner/repo")
    assert isinstance(cfg.hud, HudConfig)
    assert cfg.hud.enabled is False
    assert cfg.hud.device_vid == 0x0416
    assert cfg.hud.width == 1920
    assert cfg.hud.height == 462
    assert cfg.hud.keepalive_seconds == 1.0
    assert cfg.hud.layout == "jumbotron"
    assert cfg.hud.jumbotron_views == ["cockpit", "pipeline", "queue", "thermals"]
    assert cfg.hud.jumbotron_interval_seconds == 12.0


def test_server_hud_status_view_and_preview_endpoints() -> None:
    demo_rt = create_demo_runtime()
    try:
        svc = HudService(
            RuntimeHudCollector(demo_rt),
            options=HudRuntimeOptions(layout="jumbotron", dry_run=True),
        )
        app = create_app(demo_rt, hud_service=svc)
        client = TestClient(app)

        st_resp = client.get("/api/hud/status")
        assert st_resp.status_code == 200
        body: dict[str, Any] = st_resp.json()
        assert body["jumbotron_enabled"] is True
        assert body["active_view"] == "cockpit"
        assert body["resolution"] == {"width": 1920, "height": 462}

        # Advance slide via POST /api/hud/view
        next_resp = client.post("/api/hud/view", json={"action": "next"})
        assert next_resp.status_code == 200
        assert next_resp.json()["active_view"] == "pipeline"

        # Pin a specific slide via POST /api/hud/view
        pin_resp = client.post("/api/hud/view", json={"view": "thermals"})
        assert pin_resp.status_code == 200
        assert pin_resp.json()["active_view"] == "thermals"
        assert pin_resp.json()["jumbotron_enabled"] is False

        png_resp = client.get("/api/hud/preview.png")
        assert png_resp.status_code == 200
        assert png_resp.headers["content-type"] == "image/png"
        assert png_resp.content.startswith(b"\x89PNG")

        for slide in ("jumbotron", "cockpit", "pipeline", "queue", "thermals", "compact"):
            r = client.get(f"/api/hud/preview.png?layout={slide}")
            assert r.status_code == 200
            assert r.content.startswith(b"\x89PNG")
    finally:
        demo_rt.close()


def test_cli_hud_preview_and_setup_linux(tmp_path: Path) -> None:
    runner = CliRunner()

    out_png = tmp_path / "preview.png"
    res = runner.invoke(
        cli_app, ["hud", "preview", "--demo", "--layout", "jumbotron", "--out", str(out_png)]
    )
    assert res.exit_code == 0, res.output
    assert out_png.is_file()
    with Image.open(out_png) as im:
        assert im.size == (1920, 462)

    out_jpg = tmp_path / "preview.jpg"
    res_jpg = runner.invoke(
        cli_app,
        [
            "hud",
            "preview",
            "--demo",
            "--layout",
            "thermals",
            "--rotate",
            "180",
            "--out",
            str(out_jpg),
        ],
    )
    assert res_jpg.exit_code == 0, res_jpg.output
    assert out_jpg.is_file()
    assert out_jpg.stat().st_size < MAX_FRAME_BYTES

    res_setup = runner.invoke(cli_app, ["hud", "setup-linux", "--systemd"])
    assert res_setup.exit_code == 0, res_setup.output
    assert "0416" in res_setup.output
    assert "vibefab-hud.service" in res_setup.output

    # Vertical portrait preview (--rotate 90) renders native 462x1920 upright canvas
    out_vert = tmp_path / "preview_vert.png"
    res_vert = runner.invoke(
        cli_app,
        [
            "hud",
            "preview",
            "--demo",
            "--layout",
            "jumbotron",
            "--rotate",
            "90",
            "--out",
            str(out_vert),
        ],
    )
    assert res_vert.exit_code == 0, res_vert.output
    with Image.open(out_vert) as im:
        assert im.size == (462, 1920)


@pytest.mark.parametrize("layout", ["cockpit", "pipeline", "queue", "thermals", "compact"])
def test_portrait_renderer_all_views_and_wire_rotation(layout: str) -> None:
    from vibefab.hud.renderer import JumbotronIndicator

    snap = _sample_active_snapshot()
    renderer = HudRenderer(width=462, height=1920, layout=layout, portrait=True)
    jb = JumbotronIndicator(view_name=layout, view_index=0, total_views=4, progress=0.4)
    img = renderer.render(snap, jumbotron=jb)
    assert img.size == (462, 1920)

    # Wire encoding rotates the 462x1920 portrait image back to the panel's 1920x462 landscape buffer.
    wire_jpeg = encode_jpeg_for_panel(img, quality=85, rotate=90)
    assert wire_jpeg.startswith(b"\xff\xd8")
    assert len(wire_jpeg) < MAX_FRAME_BYTES

