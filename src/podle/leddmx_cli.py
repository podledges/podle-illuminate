"""Command-line control for LED DMX Bluetooth lights."""

from __future__ import annotations

import argparse
import asyncio
import sys

from podle.config import load_devices, load_profile
from podle.engine import Engine
from podle.outputs.leddmx import COLOR_ORDER_OPTIONS, LedDmxOutput, scan_leddmx
from podle.reactions import compose, make_reaction
from podle.signals import make_signal
from podle.themes import build_params, load_theme


def cmd_scan(args) -> int:
    try:
        found = asyncio.run(scan_leddmx(args.timeout))
    except (OSError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if not found:
        print(
            "No LED DMX advertisement found. The LED LAMP phone app may already hold the controller's only "
            "connection; PodleIlluminate did not disconnect it."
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
    signals = [make_signal(name) for name in profile.signals]
    reactions = [make_reaction(cfg, devices) for cfg in profile.reactions]
    render = compose(theme.render, reactions)
    output = LedDmxOutput(
        devices,
        send=args.send,
        name=args.name,
        address=args.address,
        color_order=args.color_order,
        rate_hz=args.rate,
        scan_timeout=args.scan_timeout,
        connect_timeout=args.connect_timeout,
    )
    fps = args.fps or profile.fps
    engine = Engine(devices, render, params, signals, [output], fps=fps)

    def ready() -> None:
        mode = "SENDING over Bluetooth" if args.send else "dry run (add --send to connect)"
        target = args.address or args.name
        print(f"{profile.name} -> LED DMX {target}   {mode}   Ctrl+C to stop")
        if args.send:
            print(f"  connected -> {output.stats.device_name}  {output.stats.address}")

    try:
        engine.run(duration=args.duration, on_ready=ready)
    except (OSError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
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
    scan.add_argument("--timeout", type=float, default=8.0, help="scan seconds (default 8)")
    scan.set_defaults(fn=cmd_scan)

    run = sub.add_parser("run", help="render a PodleIlluminate profile to one solid LED DMX colour")
    run.add_argument("profile")
    run.add_argument("--send", action="store_true", help="connect and send; otherwise validate as a dry run")
    run.add_argument("--name", default="LED DMX", help="advertised name prefix (default LED DMX)")
    run.add_argument("--address", help="exact Bluetooth address instead of matching by name")
    run.add_argument(
        "--color-order",
        choices=COLOR_ORDER_OPTIONS,
        default="auto",
        help="controller channel order (default auto: LEDDMX-03 rbg, otherwise gbr)",
    )
    run.add_argument("--rate", type=float, default=5.0, help="maximum BLE colour writes per second (default 5)")
    run.add_argument("--scan-timeout", type=float, default=8.0, help="discovery timeout seconds (default 8)")
    run.add_argument("--connect-timeout", type=float, default=15.0, help="connection timeout seconds (default 15)")
    run.add_argument("--fps", type=float, help="override the profile frame rate")
    run.add_argument("--duration", type=float, help="stop after this many seconds")
    run.set_defaults(fn=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "timeout", 1.0) <= 0:
        print("error: timeout must be positive", file=sys.stderr)
        return 2
    try:
        return args.fn(args)
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
