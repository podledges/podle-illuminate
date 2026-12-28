"""Import L-Connect's device registry into our own versioned snapshot, offline and read-only.

`illuminate inventory import` reads L-Connect's saved files (never a USB device), checks that they
describe one consistent topology, and writes ``state/inventory.json`` atomically:

* every binding in L-Connect's saved order, with MACs, device type, master, channel and rx, the
  target values L-Connect is moving towards, LED and fan counts, per-fan screen and reverse flags;
* the slot evidence L-Connect keeps for each binding (`salveIndex`, `SortIndex`, `BindingSet.Config`
  order) recorded side by side, because they disagree and none of them is proven;
* the fan and pump speed limits from L-Connect's per-device settings;
* the digest of every source file, and a digest over the snapshot itself.

The vendor files are only ever read. Format and field meanings: `docs/inventory.md`.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import json
import os
import re
import tempfile
import zlib
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from podle.wireless import registry

SCHEMA = 1
SNAPSHOT_NAME = "inventory.json"
CONTROLLER_ID = "LWireless-Controller"  # DeviceID of L-Connect's per-device settings for the wireless hub
MAX_DEVICE_FILES = 256
MAX_INFLATED_BYTES = 4 << 20
_MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}\Z")

# `dev_type` in savedDevices.config -> the `kind` devices.toml uses for it.
KIND_OF_DEV_TYPE = {0: "fans", 2: "strimer", 3: "strimer", 11: "pump"}


class InventoryError(ValueError):
    """L-Connect's files, or our snapshot, don't describe one consistent topology."""


def snapshot_path() -> Path:
    """Where the snapshot lives. Override with PODLE_INVENTORY."""
    from podle.config import home

    env = os.environ.get("PODLE_INVENTORY")
    return Path(env) if env else home() / "state" / SNAPSHOT_NAME


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RegistryMovedError(InventoryError):
    """Both were read, and L-Connect's registry no longer matches our snapshot."""


# --- reading L-Connect's files ------------------------------------------------------------


@dataclass(frozen=True)
class SourceFile:
    path: str
    sha256: str
    bytes: int


@dataclass
class VendorFiles:
    """What L-Connect has saved, read once and held in memory."""

    root: Path
    saved: bytes
    binding_set: bytes | None = None
    lcd_info: bytes | None = None
    fan_settings: dict | None = None  # Data of the LWireless-Controller "Fan" settings
    pump_settings: dict | None = None  # Data of the LWireless-Controller "Pump" settings
    sources: dict[str, SourceFile] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def _inflate(raw: bytes) -> bytes:
    """A gzip file's content, refusing anything that inflates past MAX_INFLATED_BYTES."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(raw, MAX_INFLATED_BYTES + 1)
    if len(out) > MAX_INFLATED_BYTES or d.unconsumed_tail:
        raise ValueError("inflates past the size limit")
    return out


def read_vendor_files(root: Path | None = None) -> VendorFiles:
    """Read L-Connect's registry and settings files under `root` (its ProgramData folder). Read-only."""
    root = Path(root) if root is not None else registry.lconnect_data()
    config = root / "slv3" / "config"
    saved_path = config / "savedDevices.config"
    if not saved_path.is_file():
        raise registry.missing_registry(saved_path)
    saved = registry.read_bounded(saved_path)
    out = VendorFiles(root=root, saved=saved)
    out.sources["savedDevices"] = SourceFile(str(saved_path), sha256(saved), len(saved))
    for key, name in (("binding_set", "BindingSet.Config"), ("lcd_info", "LcdInfo.Config")):
        p = config / name
        if p.is_file():
            data = registry.read_bounded(p)
            setattr(out, key, data)
            out.sources[name.split(".")[0]] = SourceFile(str(p), sha256(data), len(data))

    found: dict[str, list[tuple[Path, bytes, dict]]] = {"Fan": [], "Pump": []}
    files = sorted((root / "device").glob("*/*.0"))
    if len(files) > MAX_DEVICE_FILES:
        out.notes.append(f"{len(files)} device settings files; read only the first {MAX_DEVICE_FILES}")
        files = files[:MAX_DEVICE_FILES]
    for p in files:
        try:
            raw = registry.read_bounded(p)
            body = json.loads(_inflate(raw).decode("utf-8-sig"))
        except (OSError, ValueError, EOFError, zlib.error, gzip.BadGzipFile) as e:
            out.notes.append(f"skipped unreadable settings file {p.parent.name}/{p.name}: {e}")
            continue
        if isinstance(body, dict) and body.get("DeviceID") == CONTROLLER_ID and body.get("Type") in found:
            found[body["Type"]].append((p, raw, body.get("Data") or {}))
    for kind, attr in (("Fan", "fan_settings"), ("Pump", "pump_settings")):
        hits = found[kind]
        if len(hits) > 1:
            raise InventoryError(
                f"{len(hits)} {CONTROLLER_ID} {kind} settings files; can't tell which is current: "
                + ", ".join(f"{p.parent.name}/{p.name}" for p, _, _ in hits)
            )
        if hits:
            p, raw, data = hits[0]
            setattr(out, attr, data)
            out.sources[f"{kind.lower()}Settings"] = SourceFile(str(p), sha256(raw), len(raw))
    return out


# --- the snapshot -------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotEvidence:
    """Every index L-Connect keeps for a binding. They disagree; none is proven to address a fan."""

    saved_position: int  # 1-based place in savedDevices.config, the order L-Connect loads them in
    salve_index: int  # `salveIndex`
    sort_index: int  # `SortIndex`
    binding_set_position: int | None  # 1-based place in BindingSet.Config, None if absent there
    binding_set_sort: int | None  # its `iSort`


@dataclass(frozen=True)
class Binding:
    mac: str
    master_mac: str
    channel: int
    rx_type: int
    target_master_mac: str
    target_channel: int
    target_rx_type: int
    dev_type: int
    kind: str  # devices.toml's kind for dev_type, "" when we don't know the type
    group_name: str
    led_num: int
    bound: bool
    fans: int
    fan_types: tuple[int, ...]  # per-fan type code (`RecType`), one per fan
    lcd: tuple[bool, ...]  # per fan: L-Connect has a screen bound on it
    reverse: tuple[bool, ...]  # per fan: reverse-blade variant
    lcd_group: int  # `LcdGroup`
    slot: SlotEvidence
    # Saved readings, evidence only: neither a live measurement nor a safe minimum.
    saved_pwm: tuple[int, ...]
    saved_rpm: tuple[int, ...]
    max_rpm: int | None  # the speed limit L-Connect's settings give this device
    settings_type: int | None  # FanType / PumpType in L-Connect's settings

    def rf_device(self) -> registry.RfDevice:
        return registry.RfDevice(
            mac=self.mac,
            master_mac=self.master_mac,
            channel=self.channel,
            rx_type=self.rx_type,
            led_num=self.led_num,
            group_name=self.group_name,
            bound=self.bound,
            fans=self.fans,
            lcd=self.lcd,
        )


@dataclass(frozen=True)
class Snapshot:
    schema: int
    imported_at: str
    sources: dict[str, SourceFile]
    bindings: tuple[Binding, ...]
    digest: str = ""

    def rf_devices(self) -> dict[str, registry.RfDevice]:
        return {b.mac: b.rf_device() for b in self.bindings}

    def body(self) -> dict:
        d = asdict(self)
        d.pop("digest")
        return d

    def to_json(self) -> str:
        return json.dumps({**self.body(), "digest": self.digest}, indent=2) + "\n"


def _digest(body: dict) -> str:
    return sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _mac(value, what: str) -> str:
    mac = str(value or "").lower()
    if not _MAC.match(mac):
        raise InventoryError(f"{what} {value!r} is not a MAC address")
    return mac


def _mac_of_b64(value, what: str) -> str | None:
    """`mac_addr` and friends: the six MAC bytes, base64. None when the field is absent."""
    if value in (None, ""):
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as e:
        raise InventoryError(f"{what} is not base64: {e}") from e
    if len(raw) != 6:
        raise InventoryError(f"{what} holds {len(raw)} bytes, not a 6-byte MAC")
    return ":".join(f"{b:02x}" for b in raw)


def _ints(value, n: int | None = None) -> tuple[int, ...]:
    items = tuple(int(x) for x in registry.dotnet_list(value))
    return items[:n] if n is not None else items


def _bools(value, n: int) -> tuple[bool, ...]:
    return tuple(bool(x) for x in registry.dotnet_list(value))[:n]


def _binding_set(raw: bytes | None) -> list[dict]:
    if raw is None:
        return []
    try:
        rows = registry.dotnet_list(json.loads(raw.decode("utf-8-sig")))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise InventoryError(f"BindingSet.Config is not readable JSON: {e}") from e
    if not all(isinstance(r, dict) and "MacStr" in r for r in rows):
        raise InventoryError("BindingSet.Config: every entry must name a MacStr")
    return rows


def build_snapshot(files: VendorFiles, now: datetime | None = None, *, consistent: bool = True) -> Snapshot:
    """Check L-Connect's files describe one consistent topology, and turn them into a snapshot.

    ``consistent=False`` skips the check across devices, to see where one stands while others are moving.
    """
    rows = registry.parse_rows(files.saved)
    if not rows:
        raise InventoryError("savedDevices.config lists no devices")
    order = _binding_set(files.binding_set)
    order_pos = {str(r["MacStr"]).lower(): (i + 1, r.get("iSort")) for i, r in enumerate(order)}
    fan_cfg = files.fan_settings or {}
    pump_cfg = files.pump_settings or {}
    bindings, seen = [], set()
    for i, row in enumerate(rows):
        where = f"savedDevices.config row {i + 1}"
        try:
            rf = registry.rf_device(row, where)
            mac = _mac(row["MacStr"], f"{where}: MacStr")
            master = _mac(row["MasterMacStr"], f"{where}: MasterMacStr")
            if mac in seen:
                raise InventoryError(f"{mac} is listed twice")
            seen.add(mac)
            for key, expected in (("mac_addr", mac), ("master_mac_addr", master)):
                got = _mac_of_b64(row.get(key), f"{mac}: {key}")
                if got is not None and got != expected:
                    raise InventoryError(f"{mac}: {key} says {got}, not {expected}")
            target_master = _mac_of_b64(row.get("target_master_mac_addr"), f"{mac}: target_master_mac_addr") or master
            dev_type = int(row.get("dev_type", -1))
            fans = rf.fans
            mac_cfg = (pump_cfg.get(mac) or {}) if dev_type == 11 else (fan_cfg.get(mac) or {})
            rpm_cfg = mac_cfg.get("RPMConfig") or {}
            max_rpm = rpm_cfg.get("MaxSpeed")
            settings_type = mac_cfg.get("PumpType" if dev_type == 11 else "FanType")
            pos = order_pos.get(mac)
            bindings.append(Binding(
                mac=mac,
                master_mac=master,
                channel=rf.channel,
                rx_type=rf.rx_type,
                target_master_mac=target_master,
                target_channel=int(row.get("target_channel", rf.channel)),
                target_rx_type=int(row.get("target_rx_type", rf.rx_type)),
                dev_type=dev_type,
                kind=KIND_OF_DEV_TYPE.get(dev_type, ""),
                group_name=rf.group_name,
                led_num=rf.led_num,
                bound=rf.bound,
                fans=fans,
                fan_types=_ints(row.get("RecType"), fans),
                lcd=rf.lcd,
                reverse=_bools(row.get("IsReverse"), fans),
                lcd_group=int(row.get("LcdGroup", 0)),
                slot=SlotEvidence(
                    saved_position=i + 1,
                    salve_index=int(row.get("salveIndex", 0)),
                    sort_index=int(row.get("SortIndex", 0)),
                    binding_set_position=pos[0] if pos else None,
                    binding_set_sort=int(pos[1]) if pos and pos[1] is not None else None,
                ),
                saved_pwm=_ints(row.get("PWMS")),
                saved_rpm=_ints(row.get("Speeds")),
                max_rpm=int(max_rpm) if max_rpm is not None else None,
                settings_type=int(settings_type) if settings_type is not None else None,
            ))
        except InventoryError:
            raise
        except (KeyError, TypeError, ValueError) as e:
            raise InventoryError(f"{where}: malformed ({e})") from e
    if consistent:
        _check_topology(bindings)
    snap = Snapshot(
        schema=SCHEMA,
        imported_at=(now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        sources=dict(sorted(files.sources.items())),
        bindings=tuple(bindings),
    )
    return replace(snap, digest=_digest(snap.body()))


def _check_topology(bindings: list[Binding]) -> None:
    """Refuse a registry L-Connect is half-way through changing, or one that spans several hubs."""
    bound = [b for b in bindings if b.bound]
    for b in bound:
        moving = [
            f"{name} {now} -> {target}"
            for name, now, target in (
                ("master", b.master_mac, b.target_master_mac),
                ("channel", b.channel, b.target_channel),
                ("rx", b.rx_type, b.target_rx_type),
            )
            if now != target
        ]
        if moving:
            raise InventoryError(f"{b.mac} is mid-rebind in L-Connect ({', '.join(moving)}); import again once it settles")
    masters = {(b.master_mac, b.channel) for b in bound}
    if len(masters) > 1:
        raise InventoryError(
            "bound devices span several masters or channels: "
            + ", ".join(f"{m} ch {c}" for m, c in sorted(masters))
        )
    rx: dict[int, str] = {}
    for b in bound:
        if b.rx_type in rx:
            raise InventoryError(f"{rx[b.rx_type]} and {b.mac} share rx {b.rx_type}")
        rx[b.rx_type] = b.mac


# --- reading and writing our snapshot ------------------------------------------------------


def _binding_from(d: dict) -> Binding:
    d = dict(d)
    d["slot"] = SlotEvidence(**d["slot"])
    for k in ("fan_types", "lcd", "reverse", "saved_pwm", "saved_rpm"):
        d[k] = tuple(d[k])
    return Binding(**d)


def parse_snapshot(text: str, where: str = SNAPSHOT_NAME) -> Snapshot:
    try:
        d = json.loads(text)
    except json.JSONDecodeError as e:
        raise InventoryError(f"{where} is not readable JSON: {e}") from e
    if not isinstance(d, dict):
        raise InventoryError(f"{where} is not an inventory snapshot")
    if d.get("schema") != SCHEMA:
        raise InventoryError(f"{where} has schema {d.get('schema')!r}; this version reads {SCHEMA}. Import again")
    digest = d.pop("digest", None)
    if digest != _digest(d):
        raise InventoryError(f"{where} fails its digest check: it was edited or damaged. Import again")
    try:
        return Snapshot(
            schema=d["schema"],
            imported_at=d["imported_at"],
            sources={k: SourceFile(**v) for k, v in d["sources"].items()},
            bindings=tuple(_binding_from(b) for b in d["bindings"]),
            digest=digest,
        )
    except (KeyError, TypeError) as e:
        raise InventoryError(f"{where} is malformed: {e}") from e


def check_current(snap: Snapshot, root: Path | None = None) -> None:
    """Refuse a snapshot L-Connect's registry has moved away from, naming what moved.

    Bindings change only in L-Connect (we never pair), so a re-bind there needs a fresh import and a
    fresh check of which fan answers to which label. With no L-Connect registry to compare against
    (uninstalled, or its folder unreadable) the snapshot stands on its own.
    """
    try:
        live = build_snapshot(read_vendor_files(root))
    except FileNotFoundError:
        return
    changes = diff(snap, live, only=IDENTITY)
    if changes:
        raise RegistryMovedError(
            "L-Connect's registry has changed since the inventory import; run `illuminate inventory import` "
            "and check the fan labels again: " + "; ".join(changes)
        )


def load_snapshot(path: Path | None = None) -> Snapshot:
    path = path or snapshot_path()
    if not path.is_file():
        raise FileNotFoundError(f"no inventory snapshot at {path}; run `illuminate inventory import`")
    return parse_snapshot(registry.read_bounded(path).decode("utf-8"), str(path))


def write_snapshot(snap: Snapshot, path: Path | None = None) -> Path:
    """Write atomically: a crash leaves the old snapshot or the new one, never half of either."""
    path = Path(path or snapshot_path())
    vendor = registry.lconnect_data().resolve()
    target = path.resolve()
    if target == vendor or vendor in target.parents:
        raise InventoryError(f"refusing to write inside L-Connect's data folder ({vendor})")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(snap.to_json())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


# Saved readings L-Connect rewrites whenever it saves: evidence, not part of a binding's identity.
VOLATILE = frozenset({"saved_pwm", "saved_rpm"})


# What a binding is: re-pairing or re-flagging a device in L-Connect changes these, editing its fan curve does not.
IDENTITY = frozenset(
    {
        "mac", "master_mac", "channel", "rx_type", "target_master_mac", "target_channel", "target_rx_type",
        "dev_type", "led_num", "bound", "fans", "lcd", "reverse",
    }
)  # fmt: skip


def diff(before: Snapshot | None, after: Snapshot, only: frozenset[str] | None = None) -> list[str]:
    """What changed between two snapshots' bindings, one line per device.

    Saved readings are ignored; with `only`, so is every field outside it (and the saved order).
    """
    if before is None:
        return [f"new snapshot: {len(after.bindings)} devices"]
    old = {b.mac: b for b in before.bindings}
    new = {b.mac: b for b in after.bindings}
    lines = [f"added {mac} ({new[mac].group_name or new[mac].kind or 'unknown'})" for mac in new if mac not in old]
    lines += [f"removed {mac} ({old[mac].group_name or old[mac].kind or 'unknown'})" for mac in old if mac not in new]
    for mac in new:
        if mac not in old:
            continue
        a, b = asdict(old[mac]), asdict(new[mac])
        changed = [f"{k} {a[k]} -> {b[k]}" for k in b if k not in VOLATILE and (only is None or k in only) and a[k] != b[k]]
        if changed:
            lines.append(f"changed {mac}: " + "; ".join(changed))
    if only is None and [b.mac for b in before.bindings] != [b.mac for b in after.bindings] and not any(
        line.startswith(("added", "removed")) for line in lines
    ):
        lines.append("saved order changed")
    return lines
