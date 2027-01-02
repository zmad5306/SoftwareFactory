"""Pure-Python USB bulk driver for Thermalright Trofeo Vision 9.16" LCD (LY/LY1 protocol).

Hardware & wire-protocol reference:
- USB VID: 0x0416 (Winbond Electronics Corp.)
- USB PID: 0x5408 (LY bulk — Trofeo Vision 9.16" LCD) and 0x5409 (LY1 variant)
- Native Trofeo Vision 9.16" framebuffer canvas: 1920x462 pixels (advertised as 1920x480)
- Image encoding: baseline 4:2:0 JPEG, max payload 450,000 bytes (firmware drops larger frames)
- Endpoint addressing: auto-discovered from the active USB configuration descriptor
  (hardware units vary across EP01/EP02/EP09 OUT and EP81 IN).
- Keepalive: the display firmware reverts to its built-in boot logo ~2-3 seconds after
  the last received frame, so callers must push frames at least every ~1.0-1.5 seconds.
"""

from __future__ import annotations

import contextlib
import errno as errno_mod
import io
import logging
import struct
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from PIL import Image

logger = logging.getLogger(__name__)

TROFEO_VENDOR_ID = 0x0416
TROFEO_PID_LY = 0x5408
TROFEO_PID_LY1 = 0x5409
SUPPORTED_PIDS: tuple[int, ...] = (TROFEO_PID_LY, TROFEO_PID_LY1)

DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 462
MAX_FRAME_BYTES = 450_000
DEFAULT_KEEPALIVE_SECONDS = 1.0

HANDSHAKE_HEADER = bytes(
    [
        0x02,
        0xFF,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x01,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
        0x00,
    ]
)
HANDSHAKE_PAYLOAD = HANDSHAKE_HEADER + bytes(2032)
HANDSHAKE_READ_SIZE = 512

CHUNK_SIZE = 512
CHUNK_HEADER_SIZE = 16
CHUNK_DATA_SIZE = 496
USB_WRITE_SIZE = 4096

HANDSHAKE_TIMEOUT_MS = 1000
WRITE_TIMEOUT_MS = 5000
READ_TIMEOUT_MS = 1000

# Product-mode (PM) resolution map for known LY/LY1 displays.
_PM_RESOLUTION_MAP: dict[int, tuple[int, int]] = {
    65: (1920, 462),  # Trofeo Vision 9.16" LCD
    69: (1920, 440),  # Trofeo Vision 11.3" LCD
}


class TrofeoError(RuntimeError):
    """Base exception for Trofeo Vision USB LCD driver errors."""


class TrofeoDependencyError(TrofeoError):
    """Raised when optional HUD dependencies (`pyusb` / `Pillow`) are missing."""


class TrofeoDeviceNotFoundError(TrofeoError):
    """Raised when no supported Thermalright LY/LY1 USB LCD is attached."""


class TrofeoPermissionError(TrofeoError):
    """Raised on Linux EACCES when udev permissions for 0416:5408 are missing."""


class TrofeoBusyError(TrofeoError):
    """Raised on Linux EBUSY when another process has claimed the USB interface."""


class TrofeoHandshakeError(TrofeoError):
    """Raised when the LCD handshake response fails validation."""


@dataclass(frozen=True)
class TrofeoHandshake:
    """Parsed handshake response from a Thermalright LY/LY1 USB LCD."""

    vid: int
    pid: int
    pm: int
    sub: int
    device_id: str
    resolution: tuple[int, int]
    raw_response: bytes = field(repr=False)

    @property
    def variant(self) -> str:
        return "LY" if self.pid == TROFEO_PID_LY else "LY1"


@dataclass(frozen=True)
class TrofeoProbeResult:
    """Diagnostic information for one detected Thermalright LY/LY1 USB device."""

    vid: int
    pid: int
    bus: int | None
    address: int | None
    manufacturer: str | None
    product: str | None
    serial_number: str | None
    interface_number: int | None
    ep_out: int | None
    ep_in: int | None
    handshake: TrofeoHandshake | None = None
    error: str | None = None

    @property
    def usb_id(self) -> str:
        return f"{self.vid:04x}:{self.pid:04x}"


class BulkUsbTransport(Protocol):
    """Minimal USB bulk transport contract (implemented by PyUSB or test doubles)."""

    @property
    def vid(self) -> int: ...

    @property
    def pid(self) -> int: ...

    @property
    def ep_out(self) -> int: ...

    @property
    def ep_in(self) -> int: ...

    def open(self) -> None: ...

    def close(self) -> None: ...

    def write(self, data: bytes, timeout_ms: int = WRITE_TIMEOUT_MS) -> int: ...

    def read(self, size: int, timeout_ms: int = READ_TIMEOUT_MS) -> bytes: ...


def resolve_resolution_for_pm(pm: int) -> tuple[int, int]:
    """Return the native `(width, height)` canvas for a handshake PM byte."""
    return _PM_RESOLUTION_MAP.get(pm, (DEFAULT_WIDTH, DEFAULT_HEIGHT))


def parse_handshake_response(
    resp: bytes,
    *,
    vid: int = TROFEO_VENDOR_ID,
    pid: int = TROFEO_PID_LY,
) -> TrofeoHandshake:
    """Validate and decode a 512-byte LY/LY1 handshake reply."""
    if len(resp) < 37 or resp[0] != 0x03 or resp[1] != 0xFF or resp[8] != 0x01:
        head = resp[:16].hex(" ") if resp else "<empty>"
        raise TrofeoHandshakeError(
            f"Invalid LY handshake response from {vid:04x}:{pid:04x} "
            f"(len={len(resp)}, head=[{head}])"
        )

    raw_pm = resp[20]
    raw_sub = resp[22]
    if pid == TROFEO_PID_LY:
        clamped = 1 if raw_pm <= 3 else raw_pm
        pm = 64 + clamped
        sub = raw_sub + 1
    else:
        pm = 49 + raw_pm
        sub = raw_sub

    device_id = resp[16:20].hex()
    resolution = resolve_resolution_for_pm(pm)
    return TrofeoHandshake(
        vid=vid,
        pid=pid,
        pm=pm,
        sub=sub,
        device_id=device_id,
        resolution=resolution,
        raw_response=bytes(resp),
    )


def build_ly_chunks(payload: bytes, *, pid: int = TROFEO_PID_LY) -> bytes:
    """Pack a JPEG payload into LY/LY1 512-byte framed bulk chunks.

    Preserves two hardware-verified protocol requirements from the Thermalright
    Windows controller:
    1. ``num_chunks = len(payload) // 496 + 1`` (includes a 0-length terminator
       chunk when ``len(payload)`` is an exact multiple of 496).
    2. For LY (``0x5408``), total chunk count is zero-padded to a multiple of 4
       (yielding a multiple of 2048 bytes). LY1 (``0x5409``) uses ``chunk_cmd=2``
       without multiple-of-4 padding.
    """
    if not payload:
        raise ValueError("Cannot build LY frame chunks for an empty payload.")
    if len(payload) > MAX_FRAME_BYTES:
        raise ValueError(
            f"JPEG payload ({len(payload)} bytes) exceeds Trofeo firmware limit "
            f"({MAX_FRAME_BYTES} bytes)."
        )

    total_size = len(payload)
    num_chunks = total_size // CHUNK_DATA_SIZE + 1
    last_chunk_len = total_size % CHUNK_DATA_SIZE
    chunk_cmd = 1 if pid == TROFEO_PID_LY else 2

    chunks = bytearray(num_chunks * CHUNK_SIZE)
    for idx in range(num_chunks):
        offset = idx * CHUNK_SIZE
        data_len = last_chunk_len if idx == num_chunks - 1 else CHUNK_DATA_SIZE

        chunks[offset] = 0x01
        chunks[offset + 1] = 0xFF
        struct.pack_into("<I", chunks, offset + 2, total_size)
        struct.pack_into("<H", chunks, offset + 6, data_len)
        chunks[offset + 8] = chunk_cmd
        struct.pack_into("<H", chunks, offset + 9, num_chunks)
        struct.pack_into("<H", chunks, offset + 11, idx)
        # Bytes 13..15 remain zero padding.

        if data_len:
            src_start = idx * CHUNK_DATA_SIZE
            chunks[
                offset + CHUNK_HEADER_SIZE : offset + CHUNK_HEADER_SIZE + data_len
            ] = payload[src_start : src_start + data_len]

    if pid == TROFEO_PID_LY:
        remainder = num_chunks % 4
        if remainder != 0:
            chunks.extend(bytes((4 - remainder) * CHUNK_SIZE))

    return bytes(chunks)


def encode_jpeg_for_panel(
    image: Image.Image,
    *,
    quality: int = 85,
    max_bytes: int = MAX_FRAME_BYTES,
    rotate: int = 0,
    brightness: float = 1.0,
) -> bytes:
    """Convert a Pillow image into a hardware-safe baseline 4:2:0 JPEG frame.

    Automatically steps JPEG quality downward if the encoded frame would exceed
    the Trofeo Vision firmware ceiling (`max_bytes`, default 450,000 bytes).
    """
    try:
        from PIL import Image as PilImage
        from PIL import ImageEnhance
    except ImportError as exc:
        raise TrofeoDependencyError(
            "Pillow is required to encode HUD frames. Install with: pip install 'vibefab[hud]'"
        ) from exc

    if rotate not in (0, 90, 180, 270):
        raise ValueError(f"Unsupported rotation angle: {rotate} (expected 0, 90, 180, or 270)")

    work = image.convert("RGB")
    clamped_brightness = max(0.05, min(1.0, float(brightness)))
    if clamped_brightness < 0.999:
        work = ImageEnhance.Brightness(work).enhance(clamped_brightness)

    if rotate == 90:
        work = work.transpose(PilImage.Transpose.ROTATE_90)
    elif rotate == 180:
        work = work.transpose(PilImage.Transpose.ROTATE_180)
    elif rotate == 270:
        work = work.transpose(PilImage.Transpose.ROTATE_270)

    q = max(30, min(95, int(quality)))
    encoded = b""
    while True:
        buf = io.BytesIO()
        work.save(
            buf,
            format="JPEG",
            quality=q,
            subsampling="4:2:0",
            progressive=False,
            optimize=False,
        )
        encoded = buf.getvalue()
        if len(encoded) < max_bytes or q <= 30:
            break
        q = max(30, q - 5)

    if len(encoded) > max_bytes:
        raise TrofeoError(
            f"Encoded JPEG ({len(encoded)} bytes) still exceeds Trofeo firmware limit "
            f"({max_bytes} bytes) even at minimum quality."
        )
    return encoded


def _import_pyusb() -> tuple[Any, Any]:
    try:
        import usb.core
        import usb.util
    except ImportError as exc:
        raise TrofeoDependencyError(
            "pyusb is required to drive the Thermalright Trofeo Vision USB LCD. "
            "Install with: pip install 'vibefab[hud]' (and on Ubuntu Server: sudo apt install libusb-1.0-0)"
        ) from exc
    return usb.core, usb.util


def _discover_bulk_endpoints(device: Any, usb_util: Any) -> tuple[int, int, int] | None:
    """Inspect active USB configuration descriptors to find a Bulk OUT + IN endpoint pair."""
    try:
        cfg = device.get_active_configuration()
    except Exception:
        cfg = None

    if cfg is None:
        try:
            device.set_configuration()
            cfg = device.get_active_configuration()
        except Exception:
            return None

    found: tuple[int, int, int] | None = None
    for intf in cfg:
        ep_out: int | None = None
        ep_in: int | None = None
        for ep in intf:
            if usb_util.endpoint_type(ep.bmAttributes) != usb_util.ENDPOINT_TYPE_BULK:
                continue
            direction = usb_util.endpoint_direction(ep.bEndpointAddress)
            if direction == usb_util.ENDPOINT_OUT:
                ep_out = int(ep.bEndpointAddress)
            elif direction == usb_util.ENDPOINT_IN:
                ep_in = int(ep.bEndpointAddress)
        if ep_out is not None and ep_in is not None:
            found = (int(intf.bInterfaceNumber), ep_out, ep_in)
            break
    return found


def _translate_usb_error(exc: Exception, *, vid: int, pid: int, action: str) -> TrofeoError:
    err_no = getattr(exc, "errno", None)
    if err_no == errno_mod.EACCES:
        return TrofeoPermissionError(
            f"Permission denied accessing USB LCD {vid:04x}:{pid:04x} while {action}. "
            "Install the udev rule with `sudo vibefab hud setup-linux --install` and replug the USB cable."
        )
    if err_no == errno_mod.EBUSY:
        return TrofeoBusyError(
            f"USB LCD {vid:04x}:{pid:04x} is busy (another process holds the interface) while {action}."
        )
    return TrofeoError(f"USB error on {vid:04x}:{pid:04x} while {action}: {exc}")


class PyUsbBulkTransport:
    """libusb-backed bulk USB transport for Thermalright LY/LY1 displays."""

    def __init__(
        self,
        *,
        vid: int = TROFEO_VENDOR_ID,
        pid: int | None = None,
        serial: str | None = None,
    ) -> None:
        self._target_vid = vid
        self._target_pid = pid
        self._serial = serial
        self._vid = vid
        self._pid = pid or TROFEO_PID_LY
        self._device: Any = None
        self._interface_number: int = 0
        self._ep_out: int = 0
        self._ep_in: int = 0
        self._detached_interfaces: list[int] = []
        self._is_open = False

    @property
    def vid(self) -> int:
        return self._vid

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def ep_out(self) -> int:
        return self._ep_out

    @property
    def ep_in(self) -> int:
        return self._ep_in

    @property
    def interface_number(self) -> int:
        return self._interface_number

    def _find_device(self, usb_core: Any) -> Any:
        pids = (self._target_pid,) if self._target_pid is not None else SUPPORTED_PIDS
        for candidate_pid in pids:
            devices = list(
                usb_core.find(
                    find_all=True,
                    idVendor=self._target_vid,
                    idProduct=candidate_pid,
                )
                or []
            )
            for dev in devices:
                if self._serial:
                    try:
                        dev_serial = dev.serial_number
                    except Exception:
                        dev_serial = None
                    if dev_serial != self._serial:
                        continue
                self._vid = int(dev.idVendor)
                self._pid = int(dev.idProduct)
                return dev
        pid_desc = (
            f"{self._target_vid:04x}:{self._target_pid:04x}"
            if self._target_pid is not None
            else ", ".join(f"{self._target_vid:04x}:{p:04x}" for p in SUPPORTED_PIDS)
        )
        raise TrofeoDeviceNotFoundError(
            f"No Thermalright Trofeo Vision LCD found (searched {pid_desc}). "
            "Verify the USB cable is connected (`lsusb | grep 0416`)."
        )

    def open(self) -> None:
        if self._is_open:
            return
        usb_core, usb_util = _import_pyusb()
        try:
            dev = self._find_device(usb_core)
        except TrofeoError:
            raise
        except Exception as exc:
            raise TrofeoError(
                f"Failed to enumerate USB devices (ensure libusb-1.0-0 is installed): {exc}"
            ) from exc

        try:
            endpoints = _discover_bulk_endpoints(dev, usb_util)
            if endpoints is None:
                raise TrofeoError(
                    f"USB device {self._vid:04x}:{self._pid:04x} has no Bulk OUT+IN endpoint pair."
                )
            iface_num, ep_out, ep_in = endpoints

            # Detach kernel drivers if Linux attached any (e.g. usbhid/usb-storage).
            for check_iface in {iface_num, 0}:
                try:
                    if dev.is_kernel_driver_active(check_iface):
                        dev.detach_kernel_driver(check_iface)
                        self._detached_interfaces.append(check_iface)
                except NotImplementedError:
                    pass
                except Exception as exc:
                    err_no = getattr(exc, "errno", None)
                    if err_no in (errno_mod.EACCES, errno_mod.EBUSY):
                        raise _translate_usb_error(
                            exc,
                            vid=self._vid,
                            pid=self._pid,
                            action=f"detaching kernel driver on interface {check_iface}",
                        ) from exc

            usb_util.claim_interface(dev, iface_num)
            self._device = dev
            self._interface_number = iface_num
            self._ep_out = ep_out
            self._ep_in = ep_in
            self._is_open = True
            logger.info(
                "Opened Trofeo USB LCD %04x:%04x (iface=%d, ep_out=0x%02x, ep_in=0x%02x)",
                self._vid,
                self._pid,
                iface_num,
                ep_out,
                ep_in,
            )
        except TrofeoError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise _translate_usb_error(
                exc,
                vid=self._vid,
                pid=self._pid,
                action="opening and claiming interface",
            ) from exc

    def close(self) -> None:
        dev = self._device
        self._device = None
        self._is_open = False
        if dev is None:
            self._detached_interfaces.clear()
            return
        try:
            _, usb_util = _import_pyusb()
            with contextlib.suppress(Exception):
                usb_util.release_interface(dev, self._interface_number)
            for iface_num in self._detached_interfaces:
                with contextlib.suppress(Exception):
                    dev.attach_kernel_driver(iface_num)
            with contextlib.suppress(Exception):
                usb_util.dispose_resources(dev)
        finally:
            self._detached_interfaces.clear()

    def write(self, data: bytes, timeout_ms: int = WRITE_TIMEOUT_MS) -> int:
        if not self._is_open or self._device is None:
            raise TrofeoError("USB transport is not open.")
        try:
            return int(self._device.write(self._ep_out, data, timeout=timeout_ms))
        except Exception as exc:
            raise _translate_usb_error(
                exc, vid=self._vid, pid=self._pid, action="writing bulk frame"
            ) from exc

    def read(self, size: int, timeout_ms: int = READ_TIMEOUT_MS) -> bytes:
        if not self._is_open or self._device is None:
            raise TrofeoError("USB transport is not open.")
        try:
            raw = self._device.read(self._ep_in, size, timeout=timeout_ms)
            return bytes(raw)
        except Exception as exc:
            raise _translate_usb_error(
                exc, vid=self._vid, pid=self._pid, action="reading bulk ACK"
            ) from exc


class TrofeoLcdDriver:
    """High-level Thermalright Trofeo Vision 9.16" USB LCD protocol driver."""

    def __init__(
        self,
        transport: BulkUsbTransport | None = None,
        *,
        vid: int = TROFEO_VENDOR_ID,
        pid: int | None = None,
        serial: str | None = None,
    ) -> None:
        self._transport: BulkUsbTransport = transport or PyUsbBulkTransport(
            vid=vid,
            pid=pid,
            serial=serial,
        )
        self._handshake: TrofeoHandshake | None = None
        self._connected = False
        self._frames_sent = 0
        self._last_ack_ms: float | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def handshake(self) -> TrofeoHandshake | None:
        return self._handshake

    @property
    def frames_sent(self) -> int:
        return self._frames_sent

    @property
    def last_ack_ms(self) -> float | None:
        return self._last_ack_ms

    @property
    def resolution(self) -> tuple[int, int]:
        if self._handshake is not None:
            return self._handshake.resolution
        return (DEFAULT_WIDTH, DEFAULT_HEIGHT)

    def connect(self) -> TrofeoHandshake:
        """Open the USB transport and perform the LY/LY1 handshake."""
        self._transport.open()
        try:
            self._transport.write(HANDSHAKE_PAYLOAD, timeout_ms=HANDSHAKE_TIMEOUT_MS)
            resp = self._transport.read(HANDSHAKE_READ_SIZE, timeout_ms=HANDSHAKE_TIMEOUT_MS)
            handshake = parse_handshake_response(
                resp,
                vid=self._transport.vid,
                pid=self._transport.pid,
            )
            self._handshake = handshake
            self._connected = True
            logger.info(
                "Trofeo LCD handshake OK: %04x:%04x (%s) PM=%d SUB=%d id=%s canvas=%dx%d",
                handshake.vid,
                handshake.pid,
                handshake.variant,
                handshake.pm,
                handshake.sub,
                handshake.device_id,
                handshake.resolution[0],
                handshake.resolution[1],
            )
            return handshake
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        self._connected = False
        self._handshake = None
        self._transport.close()

    def send_jpeg(self, jpeg_bytes: bytes) -> float:
        """Send an already-encoded baseline JPEG frame over LY/LY1 bulk transfers.

        Returns the ACK latency in milliseconds.
        """
        if not self._connected:
            raise TrofeoError("TrofeoLcdDriver is not connected; call connect() first.")

        pid = self._transport.pid
        frame = build_ly_chunks(jpeg_bytes, pid=pid)
        total_bytes = len(frame)

        pos = 0
        while pos < total_bytes:
            remaining = total_bytes - pos
            if remaining >= USB_WRITE_SIZE:
                write_size = USB_WRITE_SIZE
            elif pid == TROFEO_PID_LY:
                write_size = min(2048, remaining)
            else:
                write_size = remaining
            self._transport.write(frame[pos : pos + write_size], timeout_ms=WRITE_TIMEOUT_MS)
            pos += USB_WRITE_SIZE

        t0 = time.perf_counter()
        self._transport.read(HANDSHAKE_READ_SIZE, timeout_ms=READ_TIMEOUT_MS)
        ack_ms = (time.perf_counter() - t0) * 1000.0
        self._frames_sent += 1
        self._last_ack_ms = ack_ms
        return ack_ms

    def send_image(
        self,
        image: Image.Image,
        *,
        quality: int = 85,
        rotate: int = 0,
        brightness: float = 1.0,
    ) -> tuple[bytes, float]:
        """Encode a Pillow image and transmit it to the LCD.

        Returns ``(jpeg_bytes, ack_ms)`` so callers can cache ``jpeg_bytes`` for
        zero-CPU keepalive transmissions while idle.
        """
        jpeg_bytes = encode_jpeg_for_panel(
            image,
            quality=quality,
            rotate=rotate,
            brightness=brightness,
        )
        ack_ms = self.send_jpeg(jpeg_bytes)
        return jpeg_bytes, ack_ms

    def __enter__(self) -> TrofeoLcdDriver:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def probe_trofeo_devices(
    *,
    vid: int = TROFEO_VENDOR_ID,
    pid: int | None = None,
    perform_handshake: bool = True,
) -> list[TrofeoProbeResult]:
    """Enumerate attached Thermalright LY/LY1 LCDs and optionally test handshake."""
    usb_core, usb_util = _import_pyusb()
    pids = (pid,) if pid is not None else SUPPORTED_PIDS
    results: list[TrofeoProbeResult] = []

    for candidate_pid in pids:
        devices = list(
            usb_core.find(find_all=True, idVendor=vid, idProduct=candidate_pid) or []
        )
        for dev in devices:
            dev_vid = int(dev.idVendor)
            dev_pid = int(dev.idProduct)
            bus = getattr(dev, "bus", None)
            address = getattr(dev, "address", None)
            manufacturer: str | None = None
            product: str | None = None
            serial: str | None = None
            try:
                manufacturer = dev.manufacturer
                product = dev.product
                serial = dev.serial_number
            except Exception:
                pass

            iface_num: int | None = None
            ep_out: int | None = None
            ep_in: int | None = None
            endpoints = _discover_bulk_endpoints(dev, usb_util)
            if endpoints is not None:
                iface_num, ep_out, ep_in = endpoints

            handshake: TrofeoHandshake | None = None
            err_msg: str | None = None
            if perform_handshake:
                transport = PyUsbBulkTransport(vid=dev_vid, pid=dev_pid, serial=serial)
                driver = TrofeoLcdDriver(transport)
                try:
                    handshake = driver.connect()
                    iface_num = transport.interface_number
                    ep_out = transport.ep_out
                    ep_in = transport.ep_in
                except Exception as exc:
                    err_msg = str(exc)
                finally:
                    driver.close()

            results.append(
                TrofeoProbeResult(
                    vid=dev_vid,
                    pid=dev_pid,
                    bus=bus,
                    address=address,
                    manufacturer=manufacturer,
                    product=product,
                    serial_number=serial,
                    interface_number=iface_num,
                    ep_out=ep_out,
                    ep_in=ep_in,
                    handshake=handshake,
                    error=err_msg,
                )
            )
    return results
