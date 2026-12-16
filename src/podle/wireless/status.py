"""Pure parser for the RF receiver's device status reply (``MasterDevice.RefreshList``). Offline only.

Nothing here opens USB or builds anything a transport could send: the input is the bytes an RX
dongle answered with, the output is typed records plus a verdict on whether they can be trusted.
Fakes for tests live in ``podle.wireless.fake_rx``. Layout: ``data/wireless-protocol/report.md``.

Reply to the status request ``[0x10, pages, 0, 0]``:

* byte 0 ``0x10``; byte 1 the number of devices the receiver knows; bytes 2-3 either the receiver
  firmware version (high bit set) or a motherboard fan-sync ratio;
* records start at byte 4, 42 bytes each, 10 per page, every one ending in the marker ``0x1c``.

Each record (offsets inside the record):

* 0-5 device MAC, 6-11 master MAC, 12 channel, 13 rx_type;
* 14-17 device clock, big-endian, in 0.625 ms ticks;
* 18 dev_type (``0xff`` = a master dongle, 11 = HydroShift II pump), 19 fan count (+10 when an
  INF fan is attached on the right);
* 20-23 effect index, 24-27 fan types (for dev_type 11, byte 27 is the coolant in degrees C);
* 28-35 four big-endian tachs; the high nibble of each high byte carries flags, so the RPM is the
  pair with that byte masked by ``0x0f`` (for dev_type 11, the fourth tach is the pump);
* 36-39 PWM as reported, 40 ``cmd_seq``, 41 the marker.

Raw values are kept as reported: a zero tach stays zero and an all-zero PWM is not replaced by the
vendor's synthetic 100. Whether a reading is *new* is decided only by the device clock advancing
across several reads (``ClockTracker``), never by a reply arriving or by ``cmd_seq``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

CMD_STATUS = 0x10
REQUEST_LEN = 64
RECORD_OFFSET = 4
RECORD_LEN = 42
RECORD_MARKER = 0x1C
MARKER_AT = 41
RECORDS_PER_PAGE = 10
PAGE_READ_LEN = 434  # what the vendor reads per page (MasterDevice.defalut_page_length)
MAX_PAGES = 3  # a bounded retry: never ask for more than 30 records
CLOCK_TICK_MS = 0.625
CLOCK_MODULUS = 1 << 32
DEV_TYPE_MASTER = 0xFF
DEV_TYPE_PUMP = 11  # HydroShift II (WaterBlock2)
INF_RIGHT_ATTACH = 10
TACH_MASK = 0x0F


class StatusError(ValueError):
    """A reply or record set that must not be used. ``reason`` is a short stable code."""

    def __init__(self, reason: str, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


def format_mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def build_request(pages: int = 1) -> bytes:
    """The 64-byte status request. Fan-sync bytes 2-3 are always zero: we never sync PWM."""
    if not 1 <= pages <= MAX_PAGES:
        raise ValueError(f"pages must be 1..{MAX_PAGES}")
    req = bytearray(REQUEST_LEN)
    req[0], req[1] = CMD_STATUS, pages
    return bytes(req)


def read_len(pages: int) -> int:
    return PAGE_READ_LEN * pages


@dataclass(frozen=True)
class DeviceStatus:
    mac: str
    master_mac: str
    channel: int
    rx_type: int
    clock: int  # raw ticks of 0.625 ms
    dev_type: int
    fan_count: int  # raw byte: see ``fans`` and ``inf_right_attach``
    effect_index: bytes
    fans_type: tuple[int, int, int, int]
    tach: tuple[int, int, int, int]  # RPM, flag nibbles masked off; zero kept as zero
    tach_flags: tuple[int, int, int, int]  # the high nibble of each tach's high byte, unshifted
    pwm: tuple[int, int, int, int]  # as reported, no substitution
    cmd_seq: int

    @property
    def is_master(self) -> bool:
        return self.dev_type == DEV_TYPE_MASTER

    @property
    def is_pump(self) -> bool:
        return self.dev_type == DEV_TYPE_PUMP

    @property
    def fans(self) -> int:
        return self.fan_count - INF_RIGHT_ATTACH if self.fan_count >= INF_RIGHT_ATTACH else self.fan_count

    @property
    def inf_right_attach(self) -> bool:
        return self.fan_count >= INF_RIGHT_ATTACH

    @property
    def clock_ms(self) -> float:
        return self.clock * CLOCK_TICK_MS

    @property
    def coolant_c(self) -> int | None:
        """Coolant temperature, only on a HydroShift II pump."""
        return self.fans_type[3] if self.is_pump else None

    @property
    def pump_rpm(self) -> int | None:
        """The pump tach, only on a HydroShift II pump."""
        return self.tach[3] if self.is_pump else None

    @property
    def sync_line(self) -> bool:
        return bool(self.tach_flags[0] & 0x80)

    @property
    def mb_light_sync(self) -> bool:
        return bool(self.tach_flags[0] & 0x40)

    @property
    def pwm_line(self) -> bool:
        return bool(self.tach_flags[0] & 0x20)

    @property
    def fg(self) -> bool:
        return bool(self.tach_flags[0] & 0x10)

    @property
    def rf_version(self) -> int:
        return self.tach_flags[2] | (self.tach_flags[3] >> 4)


@dataclass(frozen=True)
class StatusPage:
    """One parsed reply. ``complete`` is False when the receiver knows more devices than were read."""

    count: int  # devices the receiver says it knows
    pages: int  # pages that were requested
    records: tuple[DeviceStatus, ...]
    rx_version: int | None  # receiver firmware, when bytes 2-3 carry it
    fg_raw: int | None  # the fan-sync ratio bytes, when they don't

    @property
    def complete(self) -> bool:
        return len(self.records) == self.count

    @property
    def pages_needed(self) -> int:
        return max(1, math.ceil(self.count / RECORDS_PER_PAGE))

    def by_mac(self) -> dict[str, DeviceStatus]:
        return {r.mac: r for r in self.records}


def parse_record(rec: bytes) -> DeviceStatus:
    if len(rec) != RECORD_LEN:
        raise StatusError("truncated", f"record is {len(rec)} bytes, not {RECORD_LEN}")
    if rec[MARKER_AT] != RECORD_MARKER:
        raise StatusError("marker", f"record marker is 0x{rec[MARKER_AT]:02x}, not 0x{RECORD_MARKER:02x}")
    tach = []
    flags = []
    for i in range(4):
        hi, lo = rec[28 + 2 * i], rec[29 + 2 * i]
        flags.append(hi & 0xF0)
        tach.append(((hi & TACH_MASK) << 8) | lo)
    return DeviceStatus(
        mac=format_mac(rec[0:6]),
        master_mac=format_mac(rec[6:12]),
        channel=rec[12],
        rx_type=rec[13],
        clock=int.from_bytes(rec[14:18], "big"),
        dev_type=rec[18],
        fan_count=rec[19],
        effect_index=bytes(rec[20:24]),
        fans_type=tuple(rec[24:28]),
        tach=tuple(tach),
        tach_flags=tuple(flags),
        pwm=tuple(rec[36:40]),
        cmd_seq=rec[40],
    )


def parse_reply(buf: bytes, pages: int = 1) -> StatusPage:
    """Parse a reply to ``build_request(pages)``. Raises ``StatusError`` on anything malformed."""
    if not 1 <= pages <= MAX_PAGES:
        raise ValueError(f"pages must be 1..{MAX_PAGES}")
    if len(buf) < RECORD_OFFSET:
        raise StatusError("truncated", f"reply is {len(buf)} bytes")
    if buf[0] != CMD_STATUS:
        # The vendor's read helper hands back zeros when nothing arrived.
        reason = "no-reply" if not any(buf) else "command"
        raise StatusError(reason, f"reply starts 0x{buf[0]:02x}, not 0x{CMD_STATUS:02x}")
    count = buf[1]
    rx_version = ((buf[2] & 0x7F) << 8) | buf[3] if buf[2] & 0x80 else None
    fg_raw = None if rx_version is not None else (buf[2] << 8) | buf[3]
    n = min(count, pages * RECORDS_PER_PAGE)
    end = RECORD_OFFSET + n * RECORD_LEN
    if len(buf) < end:
        raise StatusError("truncated", f"{count} devices need {end} bytes, reply has {len(buf)}")
    records = []
    seen = set()
    for i in range(n):
        at = RECORD_OFFSET + i * RECORD_LEN
        try:
            r = parse_record(bytes(buf[at : at + RECORD_LEN]))
        except StatusError as e:
            raise StatusError(e.reason, f"record {i}: {e}") from None
        if r.mac in seen:
            raise StatusError("duplicate", f"device {r.mac} is listed twice")
        seen.add(r.mac)
        records.append(r)
    return StatusPage(count=count, pages=pages, records=tuple(records), rx_version=rx_version, fg_raw=fg_raw)


class StatusSource(Protocol):
    """An RX that answers status requests. ``hub`` names the USB parent hub it hangs off."""

    hub: str

    def read_status(self, pages: int) -> bytes: ...


def read_status(source: StatusSource, hub: str, max_pages: int = MAX_PAGES) -> StatusPage:
    """One complete status set from ``source``: one page first, then at most one wider retry.

    Refuses an RX on another hub than the TX it is meant to watch, a count beyond ``max_pages``,
    and a retry whose count disagrees with the first answer.
    """
    if source.hub != hub:
        raise StatusError("wrong-hub", f"receiver is on hub {source.hub!r}, expected {hub!r}")
    first = parse_reply(source.read_status(1), pages=1)
    if first.complete:
        return first
    need = first.pages_needed
    if need > max_pages:
        raise StatusError("count", f"receiver reports {first.count} devices, more than {max_pages} pages")
    again = parse_reply(source.read_status(need), pages=need)
    if again.count != first.count:
        raise StatusError("count", f"device count changed from {first.count} to {again.count} between reads")
    if not again.complete:
        raise StatusError("count", f"{len(again.records)} of {again.count} devices read")
    return again


@dataclass(frozen=True)
class Binding:
    """What the registry says one bound device is. ``dev_type`` None means not pinned."""

    rx_type: int
    dev_type: int | None = None


@dataclass(frozen=True)
class Topology:
    master_mac: str
    channel: int
    bindings: Mapping[str, Binding]  # device MAC (lowercase, colon-separated) -> binding


def check_bindings(page: StatusPage, topo: Topology) -> dict[str, DeviceStatus]:
    """The expected devices from a complete page, or ``StatusError`` if the set is not exactly ours.

    Every expected device must be present, bound to our master on our channel, with its rx_type and
    (when pinned) dev_type; no other device may claim our master. Other masters' devices are ignored.
    """
    if not page.complete:
        raise StatusError("count", f"{len(page.records)} of {page.count} devices read")
    master = topo.master_mac.lower()
    seen = page.by_mac()
    out = {}
    for mac, want in topo.bindings.items():
        r = seen.get(mac.lower())
        if r is None:
            raise StatusError("missing", f"bound device {mac} is not in the status set")
        if r.master_mac != master:
            raise StatusError("wrong-master", f"{mac} reports master {r.master_mac}, expected {master}")
        if r.channel != topo.channel:
            raise StatusError("identity", f"{mac} is on channel {r.channel}, expected {topo.channel}")
        if r.rx_type != want.rx_type:
            raise StatusError("identity", f"{mac} reports rx {r.rx_type}, expected {want.rx_type}")
        if want.dev_type is not None and r.dev_type != want.dev_type:
            raise StatusError("identity", f"{mac} reports dev_type {r.dev_type}, expected {want.dev_type}")
        out[r.mac] = r
    expected = {m.lower() for m in topo.bindings}
    for r in page.records:
        if not r.is_master and r.master_mac == master and r.mac not in expected:
            raise StatusError("membership", f"unexpected device {r.mac} is bound to {master}")
    return out


@dataclass(frozen=True)
class Freshness:
    state: str  # "warming" | "fresh" | "stale" | "reset"
    age_s: float  # host seconds since the device clock last advanced (inf before it ever has)
    streak: int  # consecutive plausible advances

    @property
    def fresh(self) -> bool:
        return self.state == "fresh"


@dataclass
class ClockTracker:
    """Decides whether one device's readings are new, from its clock alone.

    A reading is fresh only after ``progress_needed`` consecutive reads in which the device clock
    moved forward by a plausible amount, and the latest advance is under ``stale_after_s`` old.
    A clock that goes backwards (reboot or 32-bit wrap) or leaps further than the host clock allows
    resets the streak; a clock that stands still goes stale. These bounds are provisional until the
    receiver's caching is characterised on hardware.
    """

    stale_after_s: float = 3.0
    progress_needed: int = 2
    leap_factor: float = 2.0  # device advance may be at most leap_factor x host elapsed + leap_slack_s
    leap_slack_s: float = 2.0
    _clock: int | None = field(default=None, init=False)
    _host: float | None = field(default=None, init=False)
    _advanced_at: float | None = field(default=None, init=False)
    _first_seen: float | None = field(default=None, init=False)
    _streak: int = field(default=0, init=False)
    _reset: bool = field(default=False, init=False)

    def update(self, clock: int, now: float) -> Freshness:
        if not 0 <= clock < CLOCK_MODULUS:
            raise ValueError("clock out of range")
        prev, prev_host = self._clock, self._host
        if prev_host is not None and now < prev_host:
            raise ValueError("host time went backwards")
        self._clock, self._host = clock, now
        if self._first_seen is None:
            self._first_seen = now
        if prev is not None and prev_host is not None:
            if clock > prev:
                device_s = (clock - prev) * CLOCK_TICK_MS / 1000.0
                host_s = now - prev_host
                if device_s <= host_s * self.leap_factor + self.leap_slack_s:
                    self._streak += 1
                    self._advanced_at = now
                    self._reset = False
                else:
                    self._restart(now)
            elif clock < prev:
                self._restart(now)
        return self.freshness(now)

    def _restart(self, now: float) -> None:
        self._streak, self._advanced_at, self._reset, self._first_seen = 0, None, True, now

    def freshness(self, now: float) -> Freshness:
        age = math.inf if self._advanced_at is None else now - self._advanced_at
        since = self._advanced_at if self._advanced_at is not None else self._first_seen
        if since is not None and now - since > self.stale_after_s:
            state = "stale"  # no advance for too long, including a clock that never moved at all
        elif self._reset:
            state = "reset"
        elif self._streak >= self.progress_needed:
            state = "fresh"
        else:
            state = "warming"
        return Freshness(state=state, age_s=age, streak=self._streak)


@dataclass(frozen=True)
class Reading:
    status: DeviceStatus
    freshness: Freshness


class StatusMonitor:
    """Folds successive status sets for one topology into per-device readings with freshness.

    ``observe`` takes an already-read page and the host monotonic time it was read at, so tests can
    drive it with a fake clock. A page that fails ``check_bindings`` raises and changes nothing.
    """

    def __init__(self, topo: Topology, **tracker_kw):
        self.topo = topo
        self._trackers = {mac.lower(): ClockTracker(**tracker_kw) for mac in topo.bindings}

    def observe(self, page: StatusPage, now: float) -> dict[str, Reading]:
        devices = check_bindings(page, self.topo)
        return {mac: Reading(r, self._trackers[mac].update(r.clock, now)) for mac, r in devices.items()}

    def freshness(self, now: float) -> dict[str, Freshness]:
        """Freshness without a new read: what a missed sample looks like."""
        return {mac: t.freshness(now) for mac, t in self._trackers.items()}
