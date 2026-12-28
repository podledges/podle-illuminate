"""Command-line control for LED DMX Bluetooth lights."""

from __future__ import annotations

import argparse
import asyncio
import sys

from podle.config import load_devices, load_profile
from podle.engine import Engine
from podle.outputs.leddmx import COLOR_ORDER_OPTIONS, DISPLAY_NAME, LedDmxOutput, scan_leddmx
from podle import reactivity
from podle.signals import make_signal
from podle.themes import build_params, load_theme


def cmd_scan(args) -> int:
    found = asyncio.run(scan_leddmx())
    if not found:
        print(
            "No LED DMX advertisement found. Check that this PC's Bluetooth is switched on, that the controller "
            "has power, and that it is in range."
        )
        return 1
    for device in found:
        print(f"{device.name}  {device.address}")
    return 0


def cmd_run(args) -> int:
    devices = load_devices()
    profile = load_profile(args.profile)
    theme = load_theme(profile.theme)
    params = build_params(theme, devices, profile.palette, profile.params)
    react = reactivity.plan(profile, theme, args.react)
    signals = [make_signal(name) for name in react.signals]
    render = react.render(devices)
    output = LedDmxOutput(
        devices,
        send=args.send,
        exclude=args.exclude,
        color_order=args.color_order,
    )
    engine = Engine(devices, render, params, signals, [output], fps=profile.fps)

    def ready() -> None:
        mode = "SENDING over Bluetooth" if args.send else "dry run (add --send to connect)"
        print(f"{profile.name} -> {DISPLAY_NAME}   {mode}   Ctrl+C to stop")
        print(f"  averaging -> {', '.join(output.names)}")
        if args.send:
            print(f"  connected -> {output.stats.device_name}  {output.stats.address}")

    engine.run(duration=args.duration, on_ready=ready)
    print(f"stopped after {engine.ticks} frames; {output.stats.color_updates} colours, {output.stats.writes} BLE writes")
    for error in output.stats.errors:
        print(f"  ! {error}", file=sys.stderr)
    return 1 if output.stats.errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="illuminate-leddmx",
        description="Drive LED DMX controllers used by the LED LAMP phone app.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan", help="read-only scan for LED DMX advertisements")
    scan.set_defaults(fn=cmd_scan)

    run = sub.add_parser("run", help="render a PodleIlluminate profile to one solid LED DMX colour")
    run.add_argument("profile")
    run.add_argument("--send", action="store_true", help="connect and send; otherwise validate as a dry run")
    run.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="DEVICE",
        help="device name, role, or kind to leave out of the averaged colour, for unplugged hardware (repeatable)",
    )
    run.add_argument(
        "--color-order",
        choices=COLOR_ORDER_OPTIONS,
        default="auto",
        help="controller channel order (default auto: LEDDMX-03 rbg, otherwise gbr)",
    )
    run.add_argument("--react", choices=reactivity.MODES,
                     help="what the lights react to: off, music (the selected output device) or voice "
                          "(Podoodle and Liann); default: as the profile starts")
    run.add_argument("--duration", type=float, help="stop after this many seconds")
    run.set_defaults(fn=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
