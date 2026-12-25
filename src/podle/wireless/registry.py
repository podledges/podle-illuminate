"""Which wireless devices are bound, and where they are: L-Connect's registry, read live or from our snapshot.

Channel, rx_type and master MAC can change when devices are re-bound in L-Connect, so we read them
instead of copying them by hand. Two sources answer the same question in the same shape:

* ``LConnectRegistry``: L-Connect's own ``savedDevices.config``, read live (the default);
* ``SnapshotRegistry``: our versioned snapshot of it, written by ``illuminate inventory import``
  (`docs/inventory.md`).

One source is selected per run, and startup and the control site's Refresh both read that same
source, re-read on demand, never cached for the life of the process. A selected source that can't
be read is an error: nothing silently falls back to the other one.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

LCONNECT_DATA = Path(r"C:\ProgramData\Lian-Li\L-Connect 3")
SAVED_DEVICES = LCONNECT_DATA / "slv3" / "config" / "savedDevices.config"
SOURCES = ("lconnect", "snapshot")
MAX_FILE_BYTES = 1 << 20  # L-Connect's files are a few KB; anything this big is not one of them


def lconnect_data() -> Path:
    """L-Connect's data folder. Override with PODLE_LCONNECT_DATA (tests, or a copied backup)."""
    env = os.environ.get("PODLE_LCONNECT_DATA")
    return Path(env) if env else LCONNECT_DATA


def read_bounded(path: Path, limit: int = MAX_FILE_BYTES) -> bytes:
    """A small vendor file's bytes, refusing one too large to be what it claims to be."""
    with open(path, "rb") as f:
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"{path} is larger than {limit} bytes; refusing to read it")
    return raw


def dotnet_list(value) -> list:
    """A list in this .NET-serialized file: either a bare array or ``{"$values": [...]}``."""
    if isinstance(value, dict):
        return value.get("$values") or []
    return list(value or ())


@dataclass(frozen=True)
class RfDevice:
    mac: str
    master_mac: str
    channel: int
    rx_type: int
    led_num: int
    group_name: str
    bound: bool
    fans: int = 0
    # One flag per fan: whether L-Connect has an LCD screen bound on it. This is the one part of a
    # fan group's identity that changes when a plain fan is swapped for one with a screen.
    lcd: tuple[bool, ...] = ()


def fan_count(row: dict) -> int:
    """How many fans a saved row has.

    `fan_num` when L-Connect filled it in. Otherwise only a fan group (`dev_type` 0, or a row too
    old to carry one) has fans: count its per-fan type codes, or failing that its screen flags.
    A Strimer or pump has none, even though L-Connect pads its per-fan arrays to four entries.
    """
    n = int(row.get("fan_num") or 0)
    if n:
        return n
    if row.get("dev_type") not in (None, 0):
        return 0
    types = dotnet_list(row.get("RecType"))
    if types:
        return sum(1 for t in types if t)
    return len(dotnet_list(row.get("BindLcd")))


def parse_rows(raw: bytes, where: str = "savedDevices.config") -> list[dict]:
    """The rows of a ``savedDevices.config``, in L-Connect's saved order."""
    try:
        body = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"{where} is not readable JSON: {e}") from e
    rows = dotnet_list(body)
    if not all(isinstance(r, dict) for r in rows):
        raise ValueError(f"{where}: every device row must be an object")
    return rows


def rf_device(row: dict, where: str = "savedDevices.config") -> RfDevice:
    """One saved row as the wireless output needs it."""
    try:
        mac = str(row["MacStr"]).lower()
        flags = dotnet_list(row.get("BindLcd"))
        fans = fan_count(row)
        return RfDevice(
            mac=mac,
            master_mac=str(row["MasterMacStr"]).lower(),
            channel=int(row["channel"]),
            rx_type=int(row["rx_type"]),
            led_num=int(row["LedNum"]),
            group_name=row.get("GroupName") or "",
            bound=bool(row.get("bind_to_master")) and int(row.get("BindStatus", 0)) == 1,
            fans=fans,
            lcd=tuple(bool(x) for x in flags[:fans]),
        )
    except KeyError as e:
        raise ValueError(f"{where}: a device row has no {e.args[0]}") from e
    except (TypeError, ValueError) as e:
        raise ValueError(f"{where}: a device row has a malformed field: {e}") from e


def missing_registry(path: Path) -> FileNotFoundError:
    """The error for an absent `savedDevices.config`, with what keeps it away and the two ways back.

    L-Connect writes the file only while its "Lock bound devices" option is on, and deletes it the
    moment that turns off - including on its own, when the dongle re-enumerates and the bound devices
    briefly stop matching the master (`data/ha-control-cyberpunk-2026-12-25/report.md`).
    """
    return FileNotFoundError(
        f"no L-Connect registry at {path}. L-Connect keeps that file only while \"Lock bound devices\" "
        "is on (L-Connect > L-Wireless > binding page) and deletes it when the lock goes off. Turn the lock "
        "back on in L-Connect, or drive from our own snapshot instead: `illuminate inventory import` "
        "(`--from` a copied L-Connect folder when this file is gone) and then `--registry snapshot`"
    )


def load(path: Path | None = None) -> dict[str, RfDevice]:
    """MAC (lowercase, colon-separated) -> RfDevice, read live from L-Connect's file."""
    path = path or lconnect_data() / "slv3" / "config" / "savedDevices.config"
    try:
        raw = read_bounded(path)
    except FileNotFoundError:
        raise missing_registry(path) from None
    return {d.mac: d for d in (rf_device(r, str(path)) for r in parse_rows(raw, str(path)))}


class RegistrySource(Protocol):
    name: str

    def load(self) -> dict[str, RfDevice]: ...


class LConnectRegistry:
    """L-Connect's ``savedDevices.config``, read live each time."""

    name = "lconnect"

    def __init__(self, path: Path | None = None):
        self.path = path

    def load(self) -> dict[str, RfDevice]:
        return load(self.path)  # module-level `load`, looked up per call


class SnapshotRegistry:
    """Our imported snapshot of L-Connect's registry, re-read and re-verified each time.

    Verified twice: its own digest, and against L-Connect's live file when there is one, so a
    re-bind in L-Connect is refused with what changed instead of driving stale bindings.
    """

    name = "snapshot"

    def __init__(self, path: Path | None = None, lconnect: Path | None = None):
        self.path = path
        self.lconnect = lconnect

    def _path(self) -> Path:
        from podle.wireless.inventory import snapshot_path

        return self.path or snapshot_path()

    def load(self) -> dict[str, RfDevice]:
        from podle.wireless.inventory import check_current, load_snapshot

        snap = load_snapshot(self._path())
        check_current(snap, self.lconnect)
        return snap.rf_devices()


def select(name: str | None = None, *, path: Path | None = None) -> RegistrySource:
    """The registry source a run reads on startup and on every Refresh."""
    name = name or "lconnect"
    if name == "lconnect":
        return LConnectRegistry(path)
    if name == "snapshot":
        return SnapshotRegistry(path)
    raise ValueError(f"unknown registry source {name!r}; pick one of {', '.join(SOURCES)}")
