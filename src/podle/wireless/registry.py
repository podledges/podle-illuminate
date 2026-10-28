"""Read-only view of L-Connect's wireless device registry (``savedDevices.config``).

Channel, rx_type and master MAC can change when devices are re-bound in
L-Connect, so we read them from L-Connect's file instead of copying them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

SAVED_DEVICES = Path(r"C:\ProgramData\Lian-Li\L-Connect 3\slv3\config\savedDevices.config")


@dataclass(frozen=True)
class RfDevice:
    mac: str
    master_mac: str
    channel: int
    rx_type: int
    led_num: int
    group_name: str
    bound: bool


def load(path: Path = SAVED_DEVICES) -> dict[str, RfDevice]:
    """MAC (lowercase, colon-separated) -> RfDevice."""
    j = json.loads(path.read_text(encoding="utf-8-sig"))
    items = j["$values"] if isinstance(j, dict) else j
    out = {}
    for d in items:
        mac = d["MacStr"].lower()
        out[mac] = RfDevice(
            mac=mac,
            master_mac=d["MasterMacStr"].lower(),
            channel=int(d["channel"]),
            rx_type=int(d["rx_type"]),
            led_num=int(d["LedNum"]),
            group_name=d.get("GroupName", ""),
            bound=bool(d.get("bind_to_master")) and int(d.get("BindStatus", 0)) == 1,
        )
    return out
