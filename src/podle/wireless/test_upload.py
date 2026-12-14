"""Upload one static colour to one wireless device. Dry-run unless --send.

    python -m podle.wireless.test_upload --device "rear fans" --color 5CE1E6 --brightness 0.5
    python -m podle.wireless.test_upload --list-senders
"""

from __future__ import annotations

import argparse
import sys

import numpy as np

from podle.config import load_devices

from . import registry
from .effect import from_loop, quantize_
from .packets import EffectHeader, new_effect_index, parse_mac, upload_plan
from .transport import DryRunTransport, UsbTransport, execute


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--device", default="rear fans", help="name from devices.toml")
    p.add_argument("--color", default="5CE1E6", help="hex RGB")
    p.add_argument("--brightness", type=float, default=0.5)
    p.add_argument("--frames", type=int, default=30)
    p.add_argument("--interval", type=float, default=54.0, help="ms per frame")
    p.add_argument("--send", action="store_true", help="really write to the USB dongle")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt (with --send)")
    p.add_argument("--usb-index", type=int, default=None, help="which sender dongle, if several")
    p.add_argument("--list-senders", action="store_true", help="enumerate sender dongles (no USB writes) and exit")
    p.add_argument("--find-master", action="store_true",
                   help="ask each sender dongle for its MAC (one read-only query each; needs L-Connect closed)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = parse_args(argv)

    if a.list_senders:
        senders = UsbTransport.list_senders()
        print(f"{len(senders)} RF sender dongle(s):")
        for i, d in enumerate(senders):
            print(f"  [{i}] {d.idVendor:04x}:{d.idProduct:04x} bus {d.bus} address {d.address} port {getattr(d, 'port_numbers', None)}")
        return 0

    if a.find_master:
        rfs = registry.load().values()
        master = next(iter({r.master_mac for r in rfs if r.bound}))
        channel = next(r.channel for r in rfs if r.bound)
        print(f"devices are bound to master {master} on channel {channel}")
        for i in range(len(UsbTransport.list_senders())):
            with UsbTransport(index=i) as t:
                mac, ver = t.query_master(channel)
            print(f"  [{i}] {mac}  fw {ver}{'   <-- master' if mac == master else ''}")
        return 0

    dev = next((d for d in load_devices() if d.name == a.device), None)
    if dev is None:
        print(f"unknown device {a.device!r}", file=sys.stderr)
        return 2
    rf = registry.load().get(dev.mac.lower())
    if rf is None or not rf.bound:
        print(f"{a.device} ({dev.mac}) is not bound in L-Connect's registry", file=sys.stderr)
        return 2
    if rf.led_num != dev.led_count:
        print(f"LED count mismatch: devices.toml {dev.led_count}, L-Connect {rf.led_num}", file=sys.stderr)
        return 2

    rgb = np.array([int(a.color[i : i + 2], 16) for i in (0, 2, 4)], np.float32)
    loop = np.empty((a.frames, rf.led_num, 3), np.uint8)
    loop[:] = np.clip(rgb * a.brightness, 0, 255).astype(np.uint8)
    quantize_(loop)

    eff = from_loop(loop, a.interval, new_effect_index())
    header = EffectHeader(
        device_mac=parse_mac(rf.mac),
        master_mac=parse_mac(rf.master_mac),
        effect_index=eff.effect_index,
        total_frame=eff.total_frame,
        led_num=eff.led_num,
        interval_ms=eff.interval_ms,
    )
    plan = upload_plan(header, eff.compressed, rf.channel, rf.rx_type)

    print(f"device      {a.device}  mac {rf.mac}  channel {rf.channel}  rx_type {rf.rx_type}  leds {rf.led_num}")
    print(f"colour      #{a.color.upper()} x {a.brightness:.2f} -> {tuple(int(v) for v in loop[0, 0])}")
    print(f"effect      index {eff.effect_index.hex()}  {eff.total_frame} frames @ {eff.interval_ms} ms  {len(eff.compressed)} B compressed")
    print(f"plan        {len(plan.steps)} RF sends, {plan.packet_count} USB packets, >= {plan.min_duration_s * 1000:.0f} ms of delays")
    print(f"header usb  {plan.steps[0].usb_packets[0][:32].hex(' ')} ...")

    if not a.send:
        t = DryRunTransport()
        t.open()
        try:
            execute(plan, t, sleep=lambda _s: None)
        finally:
            t.close()
        print(f"DRY RUN: {len(t.packets)} packets validated, nothing sent. Add --send to write to the dongle.")
        return 0

    if not a.yes and input("Send to hardware? Type 'send': ").strip() != "send":
        print("aborted")
        return 1
    if a.usb_index is None:
        usb_t = UsbTransport.for_master(rf.master_mac, rf.channel)  # finds the right dongle by MAC
    else:
        usb_t = UsbTransport(index=a.usb_index)
        usb_t.open()
    try:
        mac, _ = usb_t.query_master(rf.channel)
        if mac != rf.master_mac:
            print(f"dongle {a.usb_index} is {mac}, not the master {rf.master_mac}; nothing sent", file=sys.stderr)
            return 3
        elapsed = execute(plan, usb_t)
    finally:
        usb_t.close()
    print(f"SENT in {elapsed * 1000:.0f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
