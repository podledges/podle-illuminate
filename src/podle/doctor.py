"""`illuminate doctor`: what this PC has, who owns it, and what would stop us driving it. Read-only.

Every check reads files or asks Windows for process and service state. None opens a USB device,
sends a packet, or writes a file, so it is safe to run while L-Connect is running.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from podle.wireless import inventory, registry

OK, INFO, WARN, FAIL = "ok", "info", "warn", "FAIL"
LCONNECT_SERVICES = ("LConnectService", "LConnectServiceWatcher")


@dataclass(frozen=True)
class Finding:
    level: str
    topic: str
    text: str


def _yuz_dll() -> Path:
    from podle.wireless import yuz

    return yuz.dll_path()


def _libusb_dll() -> Path:
    from podle.wireless.transport import LIBUSB_DLL  # a path only; pyusb is imported on open

    return LIBUSB_DLL


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def lconnect_processes() -> list[str]:
    from podle.wireless.transport import running_lconnect_processes

    return running_lconnect_processes()


def service_states() -> dict[str, str]:
    """Service name -> 'RUNNING', 'STOPPED', ..., 'not installed' or 'unknown'. `sc query` only reads."""
    out = {}
    for name in LCONNECT_SERVICES:
        text = _run(["sc", "query", name])
        state = next((line.split()[-1] for line in text.splitlines() if line.strip().startswith("STATE")), None)
        out[name] = state or ("not installed" if "1060" in text else "unknown")
    return out


@dataclass
class Probes:
    """Where doctor looks. Tests swap these for fakes; nothing here touches USB."""

    lconnect_data: Path
    snapshot: Path
    yuz_dll: Path
    libusb_dll: Path
    windows: bool
    processes: Callable[[], list[str]] = lconnect_processes
    services: Callable[[], dict[str, str]] = service_states

    @classmethod
    def default(cls) -> "Probes":
        return cls(
            lconnect_data=registry.lconnect_data(),
            snapshot=inventory.snapshot_path(),
            yuz_dll=_yuz_dll(),
            libusb_dll=_libusb_dll(),
            windows=sys.platform == "win32",
        )


def check_dlls(p: Probes) -> list[Finding]:
    out = []
    for name, path, why in (
        ("yuz.dll", p.yuz_dll, "the effect compressor every wireless upload needs"),
        ("libusb-1.0.dll", p.libusb_dll, "the USB library the RF dongle transport loads"),
    ):
        if path.is_file():
            out.append(Finding(OK, "dll", f"{name} present at {path}"))
        else:
            out.append(Finding(FAIL, "dll", f"{name} missing at {path}: {why}"))
    return out


def check_ownership(p: Probes) -> list[Finding]:
    if not p.windows:
        return [Finding(INFO, "owner", "not Windows: L-Connect process and service checks skipped")]
    running = p.processes()
    services = p.services()
    out = []
    if running:
        out.append(Finding(INFO, "owner", f"L-Connect owns the lights and cooling now (running: {', '.join(running)})"))
    else:
        out.append(Finding(WARN, "owner", "no L-Connect process is running: nothing of L-Connect's is commanding the fans or pump"))
    for name, state in services.items():
        out.append(Finding(INFO, "owner", f"service {name}: {state}"))
    return out


def check_lcd_cache(p: Probes) -> list[Finding]:
    path = p.lconnect_data / "slv3" / "config" / "LcdInfo.Config"
    if not path.is_file():
        return [Finding(INFO, "lcd", f"no L-Connect LCD cache at {path}")]
    try:
        raw = registry.read_bounded(path)
    except (OSError, ValueError) as e:
        return [Finding(WARN, "lcd", f"can't read {path}: {e}")]
    if not raw.strip(b"\x00 \t\r\n"):
        return [Finding(
            WARN, "lcd",
            f"L-Connect's LCD cache {path.name} is empty ({len(raw)} bytes, all NUL): L-Connect's TL screen "
            "controller expects a serial-to-group map there and can't parse this one. Left untouched; our screen "
            "output does not use it",
        )]
    return [Finding(OK, "lcd", f"L-Connect's LCD cache {path.name} has content ({len(raw)} bytes)")]


def _label(b: inventory.Binding, names: dict[str, str]) -> str:
    return names.get(b.mac) or b.group_name or b.mac


def _slot_findings(snap: inventory.Snapshot, names: dict[str, str]) -> list[Finding]:
    """Every index L-Connect keeps per binding, and whether the fan groups' ones agree.

    The fan-speed command addresses a group by a one-based slot, and slot 0 unbinds it, so a slot
    is only usable once every piece of evidence for it agrees and has been proven on the hardware.
    """
    out = []
    for b in snap.bindings:
        s = b.slot
        out.append(Finding(
            INFO, "slots",
            f"{_label(b, names):<15} saved #{s.saved_position}  salveIndex {s.salve_index}  SortIndex {s.sort_index}  "
            f"BindingSet #{s.binding_set_position or '-'}",
        ))
    fans = [b for b in snap.bindings if b.kind == "fans"]
    columns = {
        "saved order": [b.slot.saved_position for b in fans],
        "salveIndex": [b.slot.salve_index for b in fans],
        "SortIndex": [b.slot.sort_index for b in fans],
        "BindingSet order": [b.slot.binding_set_position for b in fans],
    }
    if fans and len({tuple(v) for v in columns.values()}) > 1:
        shown = "; ".join(f"{k} {'/'.join(str(x) if x is not None else '-' for x in v)}" for k, v in columns.items())
        out.append(Finding(
            WARN, "slots",
            f"fan groups {', '.join(_label(b, names) for b in fans)} have no agreed slot ({shown}): "
            "fan speed stays with L-Connect",
        ))
    return out


def _limit_findings(snap: inventory.Snapshot, names: dict[str, str]) -> list[Finding]:
    out = []
    for b in snap.bindings:
        if b.max_rpm is None or b.kind not in ("fans", "pump"):
            continue
        what = f"{b.fans} fans" if b.kind == "fans" else "pump"
        rev = " reverse" if b.kind == "fans" and b.reverse and all(b.reverse) else ""
        out.append(Finding(INFO, "limits", f"{_label(b, names)} ({what}{rev}): L-Connect's max {b.max_rpm} rpm"))
    return out


def check_registry(p: Probes, devices: list | None) -> tuple[list[Finding], inventory.Snapshot | None]:
    try:
        files = inventory.read_vendor_files(p.lconnect_data)
        live = inventory.build_snapshot(files)
    except FileNotFoundError as e:
        return [Finding(FAIL, "registry", str(e))], None
    except (OSError, ValueError) as e:
        return [Finding(FAIL, "registry", f"L-Connect's registry is unusable: {e}")], None
    out = [Finding(INFO, "registry", note) for note in files.notes]
    bound = [b for b in live.bindings if b.bound]
    master = {(b.master_mac, b.channel) for b in bound}
    where = f" on master {next(iter(master))[0]} channel {next(iter(master))[1]}" if len(master) == 1 else ""
    out.append(Finding(OK, "registry", f"{len(bound)} of {len(live.bindings)} devices bound{where}"))
    names = {d.mac.lower(): d.name for d in devices or ()}
    out += _slot_findings(live, names)
    out += _limit_findings(live, names)
    if devices is not None:
        out += _compare_devices(live, devices)
    return out, live


def _compare_devices(snap: inventory.Snapshot, devices: list) -> list[Finding]:
    by_mac = {b.mac: b for b in snap.bindings}
    out = []
    for d in devices:
        b = by_mac.get(d.mac.lower())
        if b is None:
            out.append(Finding(WARN, "devices", f"{d.name} ({d.mac}) is in devices.toml but not in L-Connect's registry"))
        elif not b.bound:
            out.append(Finding(WARN, "devices", f"{d.name} ({d.mac}) is not bound in L-Connect"))
        elif b.led_num != d.led_count:
            out.append(Finding(WARN, "devices", f"{d.name}: devices.toml has {d.led_count} LEDs, L-Connect has {b.led_num}"))
        elif b.kind and b.kind != d.kind:
            out.append(Finding(WARN, "devices", f"{d.name}: devices.toml says {d.kind}, L-Connect's type says {b.kind}"))
    named = {d.mac.lower() for d in devices}
    for b in snap.bindings:
        if b.bound and b.mac not in named:
            out.append(Finding(WARN, "devices", f"{b.mac} ({b.group_name or b.kind}) is bound in L-Connect but named nowhere in devices.toml"))
    if not out:
        out.append(Finding(OK, "devices", f"devices.toml matches L-Connect's registry ({len(devices)} devices)"))
    return out


def check_snapshot(p: Probes, live: inventory.Snapshot | None) -> list[Finding]:
    if not p.snapshot.is_file():
        return [Finding(INFO, "snapshot", f"no inventory snapshot at {p.snapshot} (`illuminate inventory import` makes one)")]
    try:
        snap = inventory.load_snapshot(p.snapshot)
    except (OSError, ValueError) as e:
        return [Finding(FAIL, "snapshot", str(e))]
    out = [Finding(OK, "snapshot", f"snapshot {p.snapshot} imported {snap.imported_at}, {len(snap.bindings)} devices")]
    if live is not None:
        changes = inventory.diff(snap, live, only=inventory.IDENTITY)
        source_moved = snap.sources.get("savedDevices") != live.sources.get("savedDevices")
        if changes:
            out.append(Finding(WARN, "snapshot", "L-Connect's registry has changed since the import: " + "; ".join(changes)))
        elif source_moved:
            out.append(Finding(INFO, "snapshot", "L-Connect re-saved its registry since the import; the bindings are unchanged"))
    return out


def run(probes: Probes | None = None, devices: list | None = None) -> list[Finding]:
    p = probes or Probes.default()
    registry_findings, live = check_registry(p, devices)
    return [
        *registry_findings,
        *check_snapshot(p, live),
        *check_lcd_cache(p),
        *check_dlls(p),
        *check_ownership(p),
    ]


def render(findings: list[Finding]) -> str:
    return "\n".join(f"[{f.level:>4}] {f.topic:<8} {f.text}" for f in findings)


def exit_code(findings: list[Finding]) -> int:
    return 1 if any(f.level == FAIL for f in findings) else 0

