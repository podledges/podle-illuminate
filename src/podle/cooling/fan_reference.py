"""Fan reference comparator and dry-run fan-duty encoder. Offline only: nothing here can send.

L-Connect sets fan speed with RF ``0x12 0x10`` (``MasterDevice.SyncPwm``), which is also its
binding command: device MAC at RF bytes 2..7, master at 8..13, rx and channel at 14 and 15, a
one-based slot at 16 (slot 0 means unbind) and the same duty at 17..20. The slot is a counter over
L-Connect's whole device list, non-fans included, so no saved index proves it. The only proof is
L-Connect's own packets: passive reference captures of the sender, L-Connect alone, taken across
restarts at different duties.

``compare`` turns such captures into a ``ReferenceMap``. It re-frames every capture from its 64-byte
USB writes, refusing a fragment out of sequence, a missing or extra one, a mismatched header or
anything else interleaved into a payload. Then, per fan group, it requires the exact envelope (every
byte but the four duties, plus the USB route) to be identical everywhere it appears, four equal
duties that are neither 0 nor 6, a nonzero slot no other group uses, a route that matches the
inventory, and at least two different duties, so the duty bytes are shown to be the only ones that
move. Each capture records the topology fingerprint of the inventory it was taken under, and the map is
bound to that: a capture from another topology is refused, and any re-binding or reorder makes the map
stale.

``encode_dry_run`` puts a typed ``FanDuty`` into a proven envelope and validates the result byte by
byte against it. This module imports no transport; only the dry-run one records its commands, and the
USB one refuses them all. ``require_live`` is the other lock: it passes only maps in
``APPROVED_MAPS``, which is empty until a real capture is approved. See ``docs/cooling.md``.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from podle.cooling.policy import FORBIDDEN_DUTIES
from podle.wireless.inventory import IDENTITY, Snapshot
from podle.wireless.packets import (
    RF_CMD,
    RF_PAYLOAD_LEN,
    USB_CMD_RF,
    USB_PACKET_LEN,
    usb_packets,
)

FRAGMENTS = 4  # one 240-byte RF payload = four 60-byte USB fragments, seq 0..3
RF_LEN = RF_PAYLOAD_LEN
RF_SUB_FAN = 0x10
DUTY = slice(17, 21)  # RF bytes 17..20: one duty per fan position, all four sent
MIN_CAPTURES = 2
MIN_DUTIES = 2  # distinct duties a group must be seen at
MAX_CAPTURE_PACKETS = 65536
SCHEMA = 1
MAP_MOVED = "the bindings changed since the reference captures; restart with a new capture"
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")

# Digests of the maps that may drive real fans. Empty: no supervised capture of this PC exists yet.
# The synthetic test fixture's digest must never be added.
APPROVED_MAPS: frozenset[str] = frozenset()


class ReferenceError(ValueError):
    """The captures don't prove one unchanging envelope per fan group."""


class FragmentError(ReferenceError):
    """A capture's USB writes don't frame into whole RF payloads."""


class StaleMapError(ReferenceError):
    """The map was proven against a topology that is no longer the current one."""


def _mac(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


# --- captures ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Capture:
    """One passive reference capture: the sender's USB OUT writes, in order."""

    name: str
    packets: tuple[bytes, ...]
    topology: str  # ``topology()`` of the inventory when it was taken


def load_captures(path: Path) -> tuple[Capture, ...]:
    """``{"schema": 1, "captures": [{"name": ..., "topology": ..., "packets": ["<64 bytes hex>", ...]}]}``.

    ``topology`` is what ``topology()`` gave for the inventory at the moment that capture was taken:
    saved order, routes and slot evidence. It can't be filled in afterwards.
    """
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ReferenceError(f"{path}: not readable capture JSON: {e}") from e
    schema = d.get("schema") if isinstance(d, dict) else None
    if isinstance(schema, bool) or schema != SCHEMA or not isinstance(d.get("captures"), list):
        raise ReferenceError(f"{path}: not a schema {SCHEMA} capture file")
    out = []
    for i, c in enumerate(d["captures"]):
        name, raw = (c.get("name"), c.get("packets")) if isinstance(c, dict) else (None, None)
        if not isinstance(name, str) or not name:
            raise ReferenceError(f"{path}: capture {i + 1} is malformed: it needs a non-empty name")
        if not isinstance(raw, list) or len(raw) > MAX_CAPTURE_PACKETS:
            raise ReferenceError(f"{path}: capture {i + 1} has no packet list, or too many")
        try:
            packets = tuple(bytes.fromhex(p) for p in raw)
        except (TypeError, ValueError) as e:
            raise ReferenceError(f"{path}: capture {i + 1} is malformed: {e}") from e
        if "topology" not in c:
            raise ReferenceError(
                f"{path}: capture {i + 1} doesn't record the device order it was taken under (no topology); capture again"
            )
        fingerprint = c["topology"]
        if not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint):
            raise ReferenceError(f"{path}: capture {i + 1} is malformed: topology is not a SHA-256 hex digest")
        out.append(Capture(name, packets, fingerprint))
    return tuple(out)


@dataclass(frozen=True)
class RfWrite:
    """One RF payload, re-framed from four fragments, and the USB route it went out on."""

    channel: int  # USB fragment byte 2: the device's current channel
    rx_type: int  # USB fragment byte 3: its current rx
    payload: bytes


def frame(capture: Capture) -> tuple[RfWrite, ...]:
    """Re-frame a capture's writes into RF payloads, refusing anything that isn't four clean fragments.

    Only RF writes (``0x10``) can carry a fan command. Another USB command between payloads (the
    read-only master query, ``0x11``) is skipped; one inside a payload is an injection.
    """
    out: list[RfWrite] = []
    parts: list[bytes] = []
    route: tuple[int, int] | None = None
    for i, pkt in enumerate(capture.packets):
        where = f"{capture.name} packet {i + 1}"
        if len(pkt) != USB_PACKET_LEN:
            raise FragmentError(f"{where}: {len(pkt)} bytes, not {USB_PACKET_LEN}")
        if pkt[0] != USB_CMD_RF:
            if parts:
                raise FragmentError(f"{where}: USB command 0x{pkt[0]:02x} inside an RF payload")
            continue
        seq = pkt[1]
        if seq != len(parts):
            raise FragmentError(f"{where}: fragment {seq} where {len(parts)} was due")
        if parts and (pkt[2], pkt[3]) != route:
            raise FragmentError(f"{where}: route ch {pkt[2]} rx {pkt[3]} changed inside a payload (was ch {route[0]} rx {route[1]})")
        route = (pkt[2], pkt[3])
        parts.append(pkt[4:])
        if len(parts) == FRAGMENTS:
            out.append(RfWrite(route[0], route[1], b"".join(parts)))
            parts, route = [], None
    if parts:
        raise FragmentError(f"{capture.name}: ends inside an RF payload ({len(parts)} of {FRAGMENTS} fragments)")
    return tuple(out)


# --- fan envelopes -------------------------------------------------------------------------


@dataclass(frozen=True)
class Envelope:
    """Every byte of a fan command except its duties: what must never change between writes."""

    channel: int  # USB route
    rx_type: int
    template: bytes  # the 240-byte RF payload with the four duty bytes zeroed

    @property
    def device_mac(self) -> str:
        return _mac(self.template[2:8])

    @property
    def master_mac(self) -> str:
        return _mac(self.template[8:14])

    @property
    def target_rx(self) -> int:
        return self.template[14]

    @property
    def target_channel(self) -> int:
        return self.template[15]

    @property
    def slot(self) -> int:
        return self.template[16]

    def key(self) -> bytes:
        return bytes((self.channel, self.rx_type)) + self.template


def duty_of(payload: bytes, where: str) -> int:
    """The one duty a fan payload carries, or ``ReferenceError`` for mixed, 0 or 6."""
    duties = payload[DUTY]
    if len(set(duties)) != 1:
        raise ReferenceError(f"{where}: mixed duties {list(duties)}; every position must carry the same one")
    if duties[0] in FORBIDDEN_DUTIES:
        raise ReferenceError(f"{where}: duty {duties[0]} is forbidden (0 stops a fan, 6 is the motherboard-sync sentinel)")
    return duties[0]


def envelope_of(w: RfWrite, where: str) -> tuple[Envelope, int]:
    p = w.payload
    if len(p) != RF_LEN:
        raise ReferenceError(f"{where}: a fan payload is {RF_LEN} bytes, got {len(p)}")
    for name, v in (("USB channel", w.channel), ("USB rx", w.rx_type)):
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 255:
            raise ReferenceError(f"{where}: {name} {v!r} is not a byte")
    if p[0] != RF_CMD or p[1] != RF_SUB_FAN:
        raise ReferenceError(f"{where}: not a fan command")
    if p[16] == 0:
        raise ReferenceError(f"{where}: slot 0 means unbind")
    if any(p[21:]):
        raise ReferenceError(f"{where}: reserved bytes 21..239 are not all zero")
    duty = duty_of(p, where)
    t = bytearray(p)
    t[DUTY] = bytes(4)
    return Envelope(w.channel, w.rx_type, bytes(t)), duty


# --- the topology a map is proven against ----------------------------------------------------


def topology(snap: Snapshot) -> str:
    """Fingerprint of every binding's identity and slot evidence, in L-Connect's saved order.

    The slot is a counter over that whole list, non-fans included, so any change to it (a device
    added, removed, re-bound or re-ordered) can move a fan's slot and makes a map stale.
    """
    body = [
        [getattr(b, f) for f in sorted(IDENTITY)] + list(asdict(b.slot).values())
        for b in snap.bindings
    ]
    return hashlib.sha256(json.dumps(body, separators=(",", ":")).encode()).hexdigest()


def fan_groups(snap: Snapshot) -> dict[str, object]:
    return {b.mac: b for b in snap.bindings if b.bound and b.kind == "fans" and b.fans > 0}


# --- the comparator ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GroupReference:
    mac: str
    envelope: Envelope
    duties: tuple[int, ...]  # every distinct duty seen, sorted
    writes: int


@dataclass(frozen=True)
class ReferenceMap:
    topology: str
    evidence: str  # hash of every captured packet, so two maps from different captures never match
    captures: tuple[str, ...]
    groups: tuple[GroupReference, ...]

    def group(self, mac: str) -> GroupReference:
        for g in self.groups:
            if g.mac == mac.lower():
                return g
        raise ReferenceError(f"{mac} has no proven reference")

    @property
    def digest(self) -> str:
        """What a live approval names: the captures, the topology and every group's exact envelope."""
        body = [self.evidence, self.topology, *(f"{g.mac} {g.envelope.key().hex()}" for g in self.groups)]
        return hashlib.sha256("\n".join(body).encode()).hexdigest()

    def check_payload(self, payload: bytes, channel: int, rx_type: int) -> None:
        """``ReferenceError`` unless this is one of our proven envelopes, with an allowed duty."""
        validate(payload, channel, rx_type, self.group(_mac(payload[2:8])))

    def check_current(self, snap: Snapshot) -> None:
        """``StaleMapError`` unless ``snap`` is the topology this map was proven against."""
        if topology(snap) != self.topology:
            raise StaleMapError(MAP_MOVED)


def require_live(ref_map: ReferenceMap) -> None:
    """``ReferenceError`` unless this exact map was approved for real fans. None is yet."""
    if ref_map.digest not in APPROVED_MAPS:
        raise ReferenceError(
            f"fan reference map {ref_map.digest[:12]} is not approved for real fans: live cooling stays "
            "locked until a supervised capture of this PC is reviewed (docs/cooling.md)"
        )


def compare(captures: tuple[Capture, ...], snap: Snapshot) -> ReferenceMap:
    """One proven envelope per bound fan group, or ``ReferenceError`` naming what isn't proven."""
    if len(captures) < MIN_CAPTURES:
        raise ReferenceError(f"{len(captures)} capture(s); at least {MIN_CAPTURES} across restarts are needed")
    if len({c.name for c in captures}) != len(captures):
        raise ReferenceError("capture names must be unique")
    current = topology(snap)
    if any(c.topology != current for c in captures):
        raise StaleMapError(MAP_MOVED)
    groups = fan_groups(snap)
    if not groups:
        raise ReferenceError("the inventory has no bound fan group")
    seen: dict[str, dict] = {}
    for c in captures:
        in_capture = set()
        for i, w in enumerate(frame(c)):
            if w.payload[0] != RF_CMD or w.payload[1] != RF_SUB_FAN:
                continue
            where = f"{c.name} RF write {i + 1}"
            env, duty = envelope_of(w, where)
            mac = env.device_mac
            b = groups.get(mac)
            if b is None:
                raise ReferenceError(f"{where}: {mac} is not a bound fan group in the inventory")
            expected = (b.channel, b.rx_type, b.target_master_mac, b.target_rx_type, b.target_channel)
            got = (env.channel, env.rx_type, env.master_mac, env.target_rx, env.target_channel)
            if got != expected:
                raise ReferenceError(f"{where}: {mac} route {got} is not the inventory's {expected}")
            s = seen.setdefault(mac, {"env": env, "where": where, "duties": set(), "writes": 0})
            if env.key() != s["env"].key():
                raise ReferenceError(f"{where}: {mac} envelope differs from {s['where']} at {_diff(s['env'], env)}")
            s["duties"].add(duty)
            s["writes"] += 1
            in_capture.add(mac)
        missing = sorted(set(groups) - in_capture)
        if missing:
            raise ReferenceError(f"{c.name}: no fan command for {', '.join(missing)}")
    slots: dict[int, str] = {}
    out = []
    for mac in groups:
        s = seen[mac]
        if len(s["duties"]) < MIN_DUTIES:
            raise ReferenceError(f"{mac}: seen only at duty {sorted(s['duties'])}; capture at {MIN_DUTIES} different duties")
        slot = s["env"].slot
        if slot in slots:
            raise ReferenceError(f"{mac} and {slots[slot]} share slot {slot}")
        slots[slot] = mac
        out.append(GroupReference(mac, s["env"], tuple(sorted(s["duties"])), s["writes"]))
    evidence = hashlib.sha256(b"".join(p for c in captures for p in c.packets)).hexdigest()
    return ReferenceMap(captures[0].topology, evidence, tuple(c.name for c in captures), tuple(out))


def _diff(a: Envelope, b: Envelope) -> str:
    """Name the first byte where two envelopes differ."""
    ka, kb = a.key(), b.key()
    first = next(i for i in range(len(ka)) if ka[i] != kb[i])
    if first < 2:
        return ("USB channel", "USB rx")[first]
    rf = first - 2
    if 2 <= rf < 8:
        return "device MAC"
    if 8 <= rf < 14:
        return "master MAC"
    return {14: "rx", 15: "channel", 16: "slot"}.get(rf, f"RF byte {rf}")


# --- the dry-run encoder ---------------------------------------------------------------------


@dataclass(frozen=True)
class FanDuty:
    """A duty in counts, 1..255: 255 is full. 0 and 6 can't be made."""

    counts: int

    def __post_init__(self) -> None:
        if isinstance(self.counts, bool) or not isinstance(self.counts, int):
            raise TypeError(f"a fan duty is an integer count, got {self.counts!r}")
        if not 0 <= self.counts <= 255:
            raise ValueError(f"a fan duty is 0..255 counts, got {self.counts}")
        if self.counts in FORBIDDEN_DUTIES:
            raise ValueError(f"duty {self.counts} is forbidden (0 stops a fan, 6 is the motherboard-sync sentinel)")


@dataclass(frozen=True)
class DryRunFanCommand:
    """What a fan command would be. Dry run only: there is no way to send it from here."""

    group: str
    duty: FanDuty
    topology: str
    channel: int
    rx_type: int
    payload: bytes

    def fragments(self) -> tuple[bytes, ...]:
        """The four USB writes it would be, for comparing against a capture byte for byte."""
        return tuple(usb_packets(self.payload, self.channel, self.rx_type))


def validate(payload: bytes, channel: int, rx_type: int, ref: GroupReference) -> int:
    """The duty, if this payload is exactly ``ref``'s envelope with four equal allowed duties."""
    env, duty = envelope_of(RfWrite(channel, rx_type, payload), f"{ref.mac} dry run")
    if env.key() != ref.envelope.key():
        raise ReferenceError(f"{ref.mac} dry run: differs from the proven envelope at {_diff(ref.envelope, env)}")
    return duty


def encode_dry_run(ref_map: ReferenceMap, snap: Snapshot, group: str, duty: FanDuty) -> DryRunFanCommand:
    """The fan command for ``group`` at ``duty``, built only from its proven envelope."""
    if not isinstance(duty, FanDuty):
        raise TypeError("encode_dry_run takes a FanDuty, not a bare number")
    ref_map.check_current(snap)
    ref = ref_map.group(group)
    p = bytearray(ref.envelope.template)
    p[DUTY] = bytes((duty.counts,) * 4)
    payload = bytes(p)
    if validate(payload, ref.envelope.channel, ref.envelope.rx_type, ref) != duty.counts:
        raise AssertionError("the encoded duty does not read back")
    return DryRunFanCommand(ref.mac, duty, ref_map.topology, ref.envelope.channel, ref.envelope.rx_type, payload)
