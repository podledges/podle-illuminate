"""A fake RF receiver for exercising ``podle.wireless.status`` offline. Never touches USB.

``encode_record``/``encode_reply`` lay out status bytes the way the receiver answers, so tests and
replays can build replies from readable values. ``FakeRx`` serves them as a ``StatusSource``: it
remembers every request it was asked, advances each device's clock as fake time moves, and can be
told to freeze, reset, drop or corrupt what it answers.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace

from .packets import parse_mac
from .status import (
    CLOCK_MODULUS,
    CLOCK_TICK_MS,
    CMD_STATUS,
    DEV_TYPE_PUMP,
    MAX_PAGES,
    RECORD_LEN,
    RECORD_MARKER,
    RECORD_OFFSET,
    RECORDS_PER_PAGE,
    REQUEST_LEN,
    read_len,
)

MASTER = "d6:13:7e:72:ab:3c"
CHANNEL = 8
HUB = "1a86:8091#1"


@dataclass(frozen=True)
class FakeDevice:
    mac: str
    rx_type: int
    dev_type: int = 0
    fans: int = 0
    tach: tuple[int, int, int, int] = (0, 0, 0, 0)
    fans_type: tuple[int, int, int, int] = (0, 0, 0, 0)
    pwm: tuple[int, int, int, int] = (0, 0, 0, 0)
    tach_flags: tuple[int, int, int, int] = (0, 0, 0, 0)
    master_mac: str = MASTER
    channel: int = CHANNEL
    clock: int = 0
    cmd_seq: int = 0
    effect_index: bytes = bytes(4)


def encode_record(d: FakeDevice) -> bytes:
    r = bytearray(RECORD_LEN)
    r[0:6] = parse_mac(d.mac)
    r[6:12] = parse_mac(d.master_mac)
    r[12], r[13] = d.channel, d.rx_type
    r[14:18] = (d.clock % CLOCK_MODULUS).to_bytes(4, "big")
    r[18], r[19] = d.dev_type, d.fans
    r[20:24] = d.effect_index
    r[24:28] = bytes(d.fans_type)
    for i, (rpm, flags) in enumerate(zip(d.tach, d.tach_flags)):
        if not 0 <= rpm <= 0x0FFF:
            raise ValueError("a tach fits in 12 bits")
        r[28 + 2 * i] = (flags & 0xF0) | (rpm >> 8)
        r[29 + 2 * i] = rpm & 0xFF
    r[36:40] = bytes(d.pwm)
    r[40], r[41] = d.cmd_seq, RECORD_MARKER
    return bytes(r)


def encode_reply(devices: list[FakeDevice], pages: int = 1, count: int | None = None,
                 rx_version: int | None = 16) -> bytes:
    """A reply holding the first ``pages`` x 10 devices, padded to the vendor's read length."""
    buf = bytearray(read_len(pages))
    buf[0] = CMD_STATUS
    buf[1] = len(devices) if count is None else count
    if rx_version is not None:
        buf[2], buf[3] = 0x80 | (rx_version >> 8), rx_version & 0xFF
    for i, d in enumerate(devices[: pages * RECORDS_PER_PAGE]):
        at = RECORD_OFFSET + i * RECORD_LEN
        buf[at : at + RECORD_LEN] = encode_record(d)
    return bytes(buf)


def this_pc() -> list[FakeDevice]:
    """The six bound devices as the 2026-12-15 saved registry lists them (see devices.toml).

    Tachs and coolant are the saved readings, not a live sample.
    """
    return [
        FakeDevice("4c:48:ef:72:ab:e1", rx_type=4, dev_type=3),
        FakeDevice("c5:94:53:62:32:e1", rx_type=5, fans=2, tach=(1406, 1814, 0, 0), pwm=(181, 181, 181, 181)),
        FakeDevice("32:d6:ee:72:ab:3c", rx_type=7, fans=2, tach=(1406, 1401, 0, 0), pwm=(181, 181, 181, 181)),
        FakeDevice("12:0e:e4:e5:66:e1", rx_type=8, dev_type=DEV_TYPE_PUMP, tach=(0, 0, 0, 3180),
                   fans_type=(0, 0, 0, 40)),
        FakeDevice("78:f3:ae:72:ab:3c", rx_type=10, fans=3, tach=(1694, 1678, 1684, 0),
                   pwm=(188, 188, 188, 188)),
        FakeDevice("81:fc:13:50:6c:e1", rx_type=9, dev_type=2),
    ]


@dataclass
class FakeRx:
    """A ``StatusSource`` backed by fake devices and a fake host clock (seconds)."""

    devices: list[FakeDevice] = field(default_factory=this_pc)
    hub: str = HUB
    now: float = 0.0
    frozen: set[str] = field(default_factory=set)  # MACs whose clock stops advancing
    count_override: int | None = None
    corrupt: bytes | None = None  # answer this instead, once
    requests: deque = field(default_factory=lambda: deque(maxlen=64))
    _base: dict[str, tuple[float, int]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        for d in self.devices:
            self._base[d.mac] = (self.now, d.clock)

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("fake time only moves forward")
        self.now += seconds

    def clock_of(self, mac: str) -> int:
        if mac not in self._base:  # a device added after construction starts counting now
            self._base[mac] = (self.now, next(d.clock for d in self.devices if d.mac == mac))
        t0, c0 = self._base[mac]
        if mac in self.frozen:
            return c0
        return (c0 + round((self.now - t0) * 1000.0 / CLOCK_TICK_MS)) % CLOCK_MODULUS

    def freeze(self, mac: str) -> None:
        self._base[mac] = (self.now, self.clock_of(mac))
        self.frozen.add(mac)

    def reboot(self, mac: str) -> None:
        """The device restarts: its clock starts again from zero."""
        self.frozen.discard(mac)
        self._base[mac] = (self.now, 0)

    def set(self, mac: str, **changes) -> None:
        self.devices = [replace(d, **changes) if d.mac == mac else d for d in self.devices]

    def read_status(self, pages: int) -> bytes:
        if not 1 <= pages <= MAX_PAGES:
            raise ValueError("pages out of range")
        req = bytearray(REQUEST_LEN)
        req[0], req[1] = CMD_STATUS, pages
        self.requests.append(bytes(req))
        if self.corrupt is not None:
            out, self.corrupt = self.corrupt, None
            return out
        live = []
        for d in self.devices:
            live.append(replace(d, clock=self.clock_of(d.mac)))
        return encode_reply(live, pages=pages, count=self.count_override)
