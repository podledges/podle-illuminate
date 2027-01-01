"""HydroShift II wireless LCD settings packet (``0x12 0x21``). See data/hydroshift-lcd/report.md.

The same 32-byte block also carries the pump speed, so every LCD update sets the pump speed too.
That makes the block a pump command, and ``AioComposer`` is its single owner: nothing else builds a
``0x12 0x21`` payload. It composes each one when it is dispatched, from the display intent plus
exactly one source of pump speed:

* ``profile`` (the default): the legacy ``pump_code`` in a profile's ``[lcd]`` table, or ``DEFAULT_PUMP_CODE``
  when it names none or there is no table;
* ``managed``: one named owner (cooling) whose requests are limited to ``MANAGED_PUMP_CODES``.
  A display intent that also names a ``pump_code`` is then a conflicting writer and is refused,
  as is a second owner, in this composer or in any other one for the same pump;
* ``leave_pump`` (``--no-lcd``): no block at all, and no managed control either, so the pump speed
  really is left alone.

``MAX_SAFE_PUMP_CODE`` limits every path to fast speeds only (lower code = faster in both of
L-Connect's tables; code 0 is full speed, not stop). The transport checks it once more on the wire.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from .packets import RF_CMD, RF_PAYLOAD_LEN, usb_packets

RF_SUB_AIO = 0x21
AIO_OFFSET = 18  # aio_param starts at this RF byte
AIO_PARAM_LEN = 32
PUMP_CODE_PARAM = 28  # aio_param bytes 28-29, big-endian
PUMP_CODE_RF = AIO_OFFSET + PUMP_CODE_PARAM  # RF bytes 46-47
MAX_SAFE_PUMP_CODE = 330  # >= 2800 rpm (H2S table), >= ~2340 rpm (HS table)
DEFAULT_PUMP_CODE = 90  # 3000 rpm in the H2S table: a display that names no pump_code
PUMP_FULL = 0  # 3200 rpm: what a managed pump gets until its owner asks for anything else
# The only codes a managed owner may ask for (H2S: 3200, 3100, 3000 rpm). The vendor's table is
# piecewise, so nothing between or beyond these is extrapolated.
MANAGED_PUMP_CODES = (0, 45, 90)

assert all(0 <= c <= MAX_SAFE_PUMP_CODE for c in (DEFAULT_PUMP_CODE, PUMP_FULL, *MANAGED_PUMP_CODES))


class PumpConflict(PermissionError):
    """A second writer for the pump speed, or a pump write that was promised not to happen."""


def check_pump_code(code) -> int:
    """``code`` if it is a fast-enough pump code, else ``ValueError``."""
    if isinstance(code, bool) or not isinstance(code, int):
        raise ValueError(f"pump_code must be an integer, got {code!r}")
    if not 0 <= code <= MAX_SAFE_PUMP_CODE:
        raise ValueError(f"pump_code must be 0..{MAX_SAFE_PUMP_CODE} (fast speeds only), got {code}")
    return code


def _clamp99(x: float) -> int:
    return max(0, min(99, int(round(x))))


def _argb(rgb: tuple[int, int, int]) -> bytes:
    return bytes((255, *rgb))


@dataclass(frozen=True)
class AioSettings:
    """What the pump screen shows. ``pump_code`` is the legacy profile override, ``None`` when unset."""

    design: int = 0  # 0-12, built-in screen design
    brightness: int = 100  # 0-100
    rotation: int = 0
    page_seconds: int = 2
    label_rgb: tuple[int, int, int] = (255, 255, 255)
    value_rgb: tuple[int, int, int] = (255, 255, 255)
    unit_rgb: tuple[int, int, int] = (255, 255, 255)
    show_cpu_temp: bool = True
    show_cpu_load: bool = True
    show_gpu_temp: bool = True
    show_gpu_load: bool = True
    show_fan_speed: bool = False
    show_pump_temp: bool = True
    pump_code: int | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.design <= 12:
            raise ValueError("design must be 0..12")
        if not 0 <= self.brightness <= 100:
            raise ValueError("brightness must be 0..100")
        for name in ("label_rgb", "value_rgb", "unit_rgb"):
            rgb = getattr(self, name)
            if len(rgb) != 3 or not all(0 <= c <= 255 for c in rgb):
                raise ValueError(f"{name} must be three 0..255 values")
        if self.pump_code is not None:
            check_pump_code(self.pump_code)


# Design 0, white, 100 brightness, 2 s. The default cooler screen (`cooler.py`) recolours it; a managed pump with
# no display intent at all shows it as it is.
DISPLAY_PRESET = AioSettings()


def aio_param(s: AioSettings, pump_code: int, cpu_temp=0.0, cpu_load=0.0, gpu_temp=0.0, gpu_load=0.0, fan_rpm=0) -> bytes:
    """The 32-byte block, laid out like ``RFController.SetAioParams``. Use ``AioComposer`` to send one."""
    check_pump_code(pump_code)
    fan = max(0, min(0xFFFF, int(fan_rpm)))
    b = bytes((
        _clamp99(cpu_temp), _clamp99(cpu_load), _clamp99(gpu_temp), _clamp99(gpu_load),
        fan >> 8, fan & 0xFF,
        max(1, min(255, s.page_seconds)),
        int(s.show_pump_temp), int(s.show_cpu_temp), int(s.show_cpu_load),
        int(s.show_gpu_temp), int(s.show_gpu_load), int(s.show_fan_speed),
    )) + _argb(s.label_rgb) + _argb(s.value_rgb) + _argb(s.unit_rgb) + bytes((
        s.brightness, 1, s.design,
        pump_code >> 8, pump_code & 0xFF,
        s.rotation & 0xFF, 0,
    ))
    assert len(b) == AIO_PARAM_LEN
    return b


def pump_code_of(rf_payload: bytes) -> int:
    return (rf_payload[PUMP_CODE_RF] << 8) | rf_payload[PUMP_CODE_RF + 1]


@dataclass(frozen=True)
class AioRoute:
    """Where a block goes: the pump, its master, and the rx and channel it is bound on."""

    mac: bytes
    master_mac: bytes
    rx_type: int
    channel: int

    def __post_init__(self) -> None:
        if len(self.mac) != 6 or len(self.master_mac) != 6:
            raise ValueError("MACs must be 6 bytes")
        if not 0 <= self.rx_type <= 255 or not 0 <= self.channel <= 255:
            raise ValueError("rx_type and channel must fit in a byte")


@dataclass(frozen=True)
class AioBlock:
    """One composed ``0x12 0x21`` RF payload, and the pump code it carries."""

    payload: bytes
    pump_code: int
    route: AioRoute
    source: str  # "profile" or "managed:<owner>"

    def usb_packets(self) -> list[bytes]:
        return usb_packets(self.payload, self.route.channel, self.route.rx_type)


# Pump MAC -> the composer a managed owner holds it through, across this process.
_managed: dict[bytes, "AioComposer"] = {}
_managed_lock = threading.Lock()


class AioComposer:
    """The single owner of one pump's ``0x12 0x21`` block. Thread-safe."""

    def __init__(self, pump_mac: bytes, *, leave_pump: bool = False):
        if len(pump_mac) != 6:
            raise ValueError("pump MAC must be 6 bytes")
        self.pump_mac = bytes(pump_mac)
        self.leave_pump = leave_pump
        self._lock = threading.Lock()
        self._owner: str | None = None
        self._request = PUMP_FULL

    @property
    def owner(self) -> str | None:
        """The managed owner, or ``None`` while the profile's ``pump_code`` decides."""
        return self._owner

    def manage_pump(self, owner: str) -> None:
        """Make ``owner`` the only source of pump speed. Starts at full speed (code 0)."""
        if not owner:
            raise ValueError("a managed pump needs a named owner")
        if self.leave_pump:
            raise PumpConflict("this run promised to leave the pump alone (--no-lcd); it can't also manage it")
        with self._lock, _managed_lock:
            if self._owner == owner:
                return
            if self._owner is not None:
                raise PumpConflict(f"the pump is already managed by {self._owner!r}; {owner!r} can't also write it")
            other = _managed.get(self.pump_mac)
            if other is not None and other is not self:
                raise PumpConflict(f"the pump is already managed by {other._owner!r} elsewhere; {owner!r} can't also write it")
            _managed[self.pump_mac] = self
            self._owner, self._request = owner, PUMP_FULL

    def request_pump(self, code: int, owner: str) -> None:
        """The managed owner's new pump code: one of ``MANAGED_PUMP_CODES``."""
        check_pump_code(code)
        if code not in MANAGED_PUMP_CODES:
            raise ValueError(f"a managed pump code must be one of {MANAGED_PUMP_CODES}, got {code}")
        with self._lock:
            if self._owner != owner:
                raise PumpConflict(f"{owner!r} does not manage this pump ({self._owner or 'the profile'} does)")
            self._request = code

    def release(self) -> None:
        """Give up a managed pump (on close): the process-wide claim and the owner go together."""
        with self._lock, _managed_lock:
            if _managed.get(self.pump_mac) is self:
                del _managed[self.pump_mac]
            self._owner, self._request = None, PUMP_FULL

    def check_display(self, display: AioSettings | None) -> None:
        """Refuse a display intent that would be a second pump writer. Call it before installing one."""
        with self._lock:
            self._check_display_locked(display)

    def _check_display_locked(self, display: AioSettings | None) -> None:
        if display is None:
            return
        if self.leave_pump:
            raise PumpConflict("this run promised to leave the pump alone (--no-lcd), but an [lcd] block was given")
        if self._owner is not None:
            if display.pump_code is not None:
                raise PumpConflict(
                    f"[lcd] pump_code {display.pump_code} conflicts with the managed pump ({self._owner!r} owns its speed)"
                )
            return
        with _managed_lock:
            other = _managed.get(self.pump_mac)
        if other is not None:
            raise PumpConflict(
                f"the pump is managed by {other._owner!r} elsewhere; a profile's [lcd] block can't also set its speed"
            )

    def compose(self, display: AioSettings | None, route: AioRoute, **readings) -> AioBlock:
        """The one ``0x12 0x21`` payload to send now: ``display`` plus the current pump source."""
        if route.mac != self.pump_mac:
            raise PumpConflict(f"route is for {route.mac.hex(':')}, not this composer's pump {self.pump_mac.hex(':')}")
        with self._lock:
            self._check_display_locked(display)
            if self._owner is not None:
                code, source = self._request, f"managed:{self._owner}"
                display = display or DISPLAY_PRESET
            elif display is None:
                raise ValueError("nothing to compose: no [lcd] settings and no managed pump")
            else:
                code = DEFAULT_PUMP_CODE if display.pump_code is None else display.pump_code
                source = "profile"
        param = aio_param(display, code, **readings)
        p = bytearray(RF_PAYLOAD_LEN)
        p[0], p[1] = RF_CMD, RF_SUB_AIO
        p[2:8] = route.mac
        p[8:14] = route.master_mac
        p[14] = route.rx_type
        p[15] = route.channel
        p[AIO_OFFSET : AIO_OFFSET + AIO_PARAM_LEN] = param
        payload = bytes(p)
        if pump_code_of(payload) != code:  # the block must say what was decided, or not go out
            raise AssertionError("composed pump code does not match the request")
        return AioBlock(payload, code, route, source)
