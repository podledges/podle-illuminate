"""Read-only view of L-Connect's wireless device registry (``savedDevices.config``).

Channel, rx_type and master MAC can change when devices are re-bound in
L-Connect, so we read them from L-Connect's file instead of copying them.
The file is re-read on demand (the control site's Refresh), never cached for
the life of the process: binding a device in L-Connect must be able to reach us.

``PODLE_SAVED_DEVICES`` points the loader at a different file, which is how a
registry can be exercised without L-Connect's own.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

SAVED_DEVICES = Path(r"C:\ProgramData\Lian-Li\L-Connect 3\slv3\config\savedDevices.config")


def saved_devices_path() -> Path:
    env = os.environ.get("PODLE_SAVED_DEVICES")
    return Path(env) if env else SAVED_DEVICES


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


def load(path: Path | None = None) -> dict[str, RfDevice]:
    """MAC (lowercase, colon-separated) -> RfDevice."""
    j = json.loads((path or saved_devices_path()).read_text(encoding="utf-8-sig"))
    items = j["$values"] if isinstance(j, dict) else j
    out = {}
    for d in items:
        mac = d["MacStr"].lower()
        fans = int(d.get("fan_num", 0))
        out[mac] = RfDevice(
            mac=mac,
            master_mac=d["MasterMacStr"].lower(),
            channel=int(d["channel"]),
            rx_type=int(d["rx_type"]),
            led_num=int(d["LedNum"]),
            group_name=d.get("GroupName", ""),
            bound=bool(d.get("bind_to_master")) and int(d.get("BindStatus", 0)) == 1,
            fans=fans,
            lcd=tuple(bool(x) for x in (d.get("BindLcd") or [])[:fans]),
        )
    return out
