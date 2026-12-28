"""Output transport for the HydroShift II LCD-S screen (USB ``1cbe:a034``).

Strictly isolated from the TL fan screen transport (`1cbe:0006`) and from the RF dongle / cooling
composer (`podle.wireless.aio`):

* Only enumerates VID ``0x1CBE``, PID ``0xA034``.
* Requires an explicit, pinned USB serial (never auto-picks the first attached device, never guesses
  from an RF MAC, and never falls back to another PID).
* Validates the expected interface and endpoints before claiming, never resets, detaches kernel
  drivers, installs drivers, updates firmware, or runs vendor initialization (`SetFrameRate`,
  `GetH2Params`, `SendPumpFan`, `SwitchToDesktop`).
* Passes every write through `check_h2s_frame` (defaulting to command 101 JPEG only) and performs
  one bounded write plus one bounded 512-byte reply read, failing closed on short write, timeout,
  or empty reply.
* Guards against concurrent opens both in-process and across processes with an advisory lock.
"""

from __future__ import annotations

import os
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from podle.outputs.tl_lcd import _backend, _dispose, _serial
from podle.screens.h2s_frame import check_h2s_frame

VID, PID = 0x1CBE, 0xA034
INTERFACE = 0
EP_OUT, EP_IN = 0x01, 0x81
WRITE_TIMEOUT_MS = 1000  # vendor WinUsbH2S uses 200 ms; 1000 ms accommodates larger 480x480 stills
READ_TIMEOUT_MS = 2000  # matches WinUsbH2S.Read 2000 ms
REPLY_LEN = 512

_OPEN_LOCK = threading.Lock()
_OPEN_SERIALS: set[str] = set()


def list_h2s(libusb_dll: Path | None = None) -> list[tuple[str | None, object]]:
    """Every attached HydroShift II LCD-S USB device as (serial or None if unreadable, device).

    Claims nothing, writes nothing, and runs no initialization commands.
    """
    import usb.core

    devs = usb.core.find(find_all=True, idVendor=VID, idProduct=PID, backend=_backend(libusb_dll)) or []
    return [(_serial(d), d) for d in devs]


@dataclass
class DryRunH2STransport:
    """Checks and records H2S frames (the last 8). Never touches USB."""

    serial: str
    allow_png: bool = False
    frames: deque = field(default_factory=lambda: deque(maxlen=8))
    count: int = 0
    is_open: bool = False

    def open(self) -> None:
        self.is_open = True

    def write(self, frame) -> None:
        if not self.is_open:
            raise RuntimeError("H2S transport not open")
        check_h2s_frame(frame, allow_png=self.allow_png)
        self.frames.append(bytes(frame))
        self.count += 1

    def close(self) -> None:
        self.is_open = False


def _acquire_file_lock(path: Path):
    """Non-blocking cross-process advisory lock on `path`; raises RuntimeError if another process holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        fh.close()
        raise RuntimeError(f"H2S screen lock {path.name} is held by another process: {e}") from e
    return fh


def _release_file_lock(fh) -> None:
    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            fh.close()
        except OSError:
            pass


def _verify_descriptors(dev, *, interface: int, ep_out: int, ep_in: int) -> None:
    """Confirm VID/PID (when exposed) and that `interface` exposes both expected endpoints before claiming."""
    vid = getattr(dev, "idVendor", None)
    pid = getattr(dev, "idProduct", None)
    if vid is not None and pid is not None and (vid != VID or pid != PID):
        raise RuntimeError(f"unexpected USB device {vid:04x}:{pid:04x}; refusing to open as H2S ({VID:04x}:{PID:04x})")
    get_cfg = getattr(dev, "get_active_configuration", None)
    if get_cfg is None:
        raise RuntimeError("H2S device exposes no USB configuration descriptor; refusing to guess endpoints")
    cfg = get_cfg()
    try:
        intf = cfg[(interface, 0)]
    except Exception as e:
        raise RuntimeError(f"H2S device has no interface {interface}: {e}") from e
    addrs = {getattr(ep, "bEndpointAddress", None) for ep in intf}
    if ep_out not in addrs or ep_in not in addrs:
        found_str = ", ".join(f"0x{a:02x}" for a in sorted(a for a in addrs if isinstance(a, int))) or "none"
        raise RuntimeError(
            f"H2S interface {interface} missing expected endpoints 0x{ep_out:02x}/0x{ep_in:02x} (found: {found_str})"
        )


class H2SUsbTransport:
    """Real USB writes to the one HydroShift II LCD-S whose USB serial is `serial`."""

    def __init__(
        self,
        serial: str,
        *,
        libusb_dll: Path | None = None,
        interface: int = INTERFACE,
        ep_out: int = EP_OUT,
        ep_in: int = EP_IN,
        allow_png: bool = False,
        lock_path: Path | None = None,
    ):
        pin = (serial or "").strip().upper()
        if not pin:
            raise ValueError("H2S USB transport requires an explicit pinned USB serial")
        self.serial = pin
        self.libusb_dll = libusb_dll
        self.interface = interface
        self.ep_out = ep_out
        self.ep_in = ep_in
        self.allow_png = allow_png
        self._lock_path = lock_path
        self._dev = None
        self._lock_fh = None
        self._held_in_process = False
        self.last_reply: bytes | None = None

    def _default_lock_path(self) -> Path:
        from podle.config import home

        return home() / "state" / f".h2s-lcd-{self.serial}.lock"

    def open(self) -> None:
        import usb.util

        with _OPEN_LOCK:
            if self.serial in _OPEN_SERIALS:
                raise RuntimeError(f"H2S screen {self.serial} is already open in this process")
            _OPEN_SERIALS.add(self.serial)
            self._held_in_process = True

        try:
            self._lock_fh = _acquire_file_lock(self._lock_path or self._default_lock_path())
            found = list_h2s(self.libusb_dll)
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
                _verify_descriptors(dev, interface=self.interface, ep_out=self.ep_out, ep_in=self.ep_in)
                usb.util.claim_interface(dev, self.interface)
            except Exception as e:
                _dispose(dev)
                raise RuntimeError(f"H2S screen {self.serial} is busy or not accessible: {e}") from e
            self._dev = dev
        except BaseException:
            self._release_locks()
            raise

    def write(self, frame) -> None:
        if self._dev is None:
            raise RuntimeError("H2S transport not open")
        check_h2s_frame(frame, allow_png=self.allow_png)
        n = self._dev.write(self.ep_out, frame, timeout=WRITE_TIMEOUT_MS)
        if n != len(frame):
            raise OSError(f"short write to H2S screen {self.serial}: {n}/{len(frame)}")
        try:
            reply = self._dev.read(self.ep_in, REPLY_LEN, timeout=READ_TIMEOUT_MS)
        except Exception as e:
            raise OSError(f"H2S screen {self.serial} reply failed: {e}") from e
        if reply is None or len(reply) == 0:
            raise OSError(f"H2S screen {self.serial} returned an empty reply")
        self.last_reply = bytes(reply)

    def _release_locks(self) -> None:
        fh, self._lock_fh = self._lock_fh, None
        _release_file_lock(fh)
        if self._held_in_process:
            with _OPEN_LOCK:
                _OPEN_SERIALS.discard(self.serial)
            self._held_in_process = False

    def close(self) -> None:
        dev, self._dev = self._dev, None
        try:
            if dev is not None:
                import usb.util

                try:
                    usb.util.release_interface(dev, self.interface)
                except Exception:
                    pass
                finally:
                    _dispose(dev)
        finally:
            self._release_locks()
