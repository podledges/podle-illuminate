"""Output transport for the HydroShift II LCD-S screen (USB ``1cbe:a034``).

Strictly isolated from the TL fan screen transport (`1cbe:0006`) and from the RF dongle / cooling
composer (`podle.wireless.aio`):

* Only enumerates VID ``0x1CBE``, PID ``0xA034``.
* Requires an explicit, pinned USB serial (never auto-picks the first attached device, never guesses
  from an RF MAC, and never falls back to another PID).
* Validates the expected interface and endpoints before claiming, never resets, detaches kernel
  drivers, installs drivers, updates firmware, or runs vendor initialization (`SetFrameRate`,
  `GetH2Params`, `SendPumpFan`, `SwitchToDesktop`).
* Passes every write through `check_h2s_frame` (command 101 JPEG only) and performs
  one bounded write plus one bounded 512-byte reply read, failing closed on short write, timeout,
  or empty reply.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from podle.outputs.tl_lcd import _backend, _dispose, _serial
from podle.screens.h2s_frame import check_h2s_frame

VID, PID = 0x1CBE, 0xA034
INTERFACE = 0
EP_OUT, EP_IN = 0x01, 0x81
WRITE_TIMEOUT_MS = 1000  # vendor WinUsbH2S uses 200 ms; 1000 ms accommodates larger 480x480 stills
READ_TIMEOUT_MS = 2000  # matches WinUsbH2S.Read 2000 ms
REPLY_LEN = 512


def list_h2s() -> list[tuple[str | None, object]]:
    """Every attached HydroShift II LCD-S USB device as (serial or None if unreadable, device).

    Claims nothing, writes nothing, and runs no initialization commands.
    """
    import usb.core

    devs = usb.core.find(find_all=True, idVendor=VID, idProduct=PID, backend=_backend(None)) or []
    return [(_serial(d), d) for d in devs]


@dataclass
class DryRunH2STransport:
    """Checks and records H2S frames (the last 8). Never touches USB."""

    serial: str
    frames: deque = field(default_factory=lambda: deque(maxlen=8))
    count: int = 0
    is_open: bool = False

    def open(self) -> None:
        self.is_open = True

    def write(self, frame) -> None:
        if not self.is_open:
            raise RuntimeError("H2S transport not open")
        check_h2s_frame(frame)
        self.frames.append(bytes(frame))
        self.count += 1

    def close(self) -> None:
        self.is_open = False


def _verify_descriptors(dev) -> None:
    """Confirm VID/PID (when exposed) and that `INTERFACE` exposes both expected endpoints before claiming."""
    vid = getattr(dev, "idVendor", None)
    pid = getattr(dev, "idProduct", None)
    if vid is not None and pid is not None and (vid != VID or pid != PID):
        raise RuntimeError(f"unexpected USB device {vid:04x}:{pid:04x}; refusing to open as H2S ({VID:04x}:{PID:04x})")
    get_cfg = getattr(dev, "get_active_configuration", None)
    if get_cfg is None:
        raise RuntimeError("H2S device exposes no USB configuration descriptor; refusing to guess endpoints")
    cfg = get_cfg()
    try:
        intf = cfg[(INTERFACE, 0)]
    except Exception as e:
        raise RuntimeError(f"H2S device has no interface {INTERFACE}: {e}") from e
    addrs = {getattr(ep, "bEndpointAddress", None) for ep in intf}
    if EP_OUT not in addrs or EP_IN not in addrs:
        found_str = ", ".join(f"0x{a:02x}" for a in sorted(a for a in addrs if isinstance(a, int))) or "none"
        raise RuntimeError(
            f"H2S interface {INTERFACE} missing expected endpoints 0x{EP_OUT:02x}/0x{EP_IN:02x} (found: {found_str})"
        )


class H2SUsbTransport:
    """Real USB writes to the one HydroShift II LCD-S whose USB serial is `serial`."""

    def __init__(self, serial: str):
        pin = (serial or "").strip().upper()
        if not pin:
            raise ValueError("H2S USB transport requires an explicit pinned USB serial")
        self.serial = pin
        self._dev = None

    def open(self) -> None:
        import usb.util

        found = list_h2s()
        matches = [d for s, d in found if s == self.serial]
        if not matches:
            unread = sum(1 for s, _ in found if s is None)
            why = (
                f"; {unread} attached H2S device(s) would not give their serial (busy, perhaps held by L-Connect)"
                if unread
                else ""
            )
            for _, d in found:
                _dispose(d)
            raise RuntimeError(f"H2S screen {self.serial} is not attached{why}")
        if len(matches) > 1:
            for _, d in found:
                _dispose(d)
            raise RuntimeError(f"two H2S screens report serial {self.serial}; refusing to guess")
        for _, d in found:
            if d is not matches[0]:
                _dispose(d)
        dev = matches[0]
        try:
            _verify_descriptors(dev)
            usb.util.claim_interface(dev, INTERFACE)
        except Exception as e:
            _dispose(dev)
            raise RuntimeError(f"H2S screen {self.serial} is busy or not accessible: {e}") from e
        self._dev = dev

    def write(self, frame) -> None:
        if self._dev is None:
            raise RuntimeError("H2S transport not open")
        check_h2s_frame(frame)
        n = self._dev.write(EP_OUT, frame, timeout=WRITE_TIMEOUT_MS)
        if n != len(frame):
            raise OSError(f"short write to H2S screen {self.serial}: {n}/{len(frame)}")
        try:
            reply = self._dev.read(EP_IN, REPLY_LEN, timeout=READ_TIMEOUT_MS)
        except Exception as e:
            raise OSError(f"H2S screen {self.serial} reply failed: {e}") from e
        if reply is None or len(reply) == 0:
            raise OSError(f"H2S screen {self.serial} returned an empty reply")

    def close(self) -> None:
        dev, self._dev = self._dev, None
        if dev is not None:
            import usb.util

            try:
                usb.util.release_interface(dev, INTERFACE)
            except Exception:
                pass
            finally:
                _dispose(dev)
