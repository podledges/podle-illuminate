"""`illuminate list` and `illuminate run <profile> --output preview`."""

from __future__ import annotations

import argparse
import sys
import webbrowser

from podle.config import list_profiles, load_devices, load_profile
from podle.engine import Engine
from podle.outputs import OUTPUTS, PLANNED, PreviewOutput
from podle.signals import SIGNALS, make_signal
from podle.themes import build_params, list_themes, load_theme


def cmd_list(args) -> int:
    print("profiles:", ", ".join(list_profiles()) or "(none)")
    print("themes:  ", ", ".join(list_themes()))
    print("signals: ", ", ".join(SIGNALS))
    print("outputs: ", ", ".join(OUTPUTS), f"(planned: {', '.join(PLANNED)})")
    print("devices:")
    for d in load_devices():
        print(f"  {d.name:<12} {d.mac}  {d.kind:<8} {d.led_count:>4} LEDs  {d.role}")
    return 0


def cmd_run(args) -> int:
    if args.output in PLANNED:
        print(f"output {args.output!r} isn't built yet (needs the Phase 0 protocol work)", file=sys.stderr)
        return 2
    devices = load_devices()
    profile = load_profile(args.profile)
    theme = load_theme(profile.theme)
    params = build_params(theme, devices, profile.palette, profile.params)
    signals = [make_signal(n) for n in profile.signals]

    out = PreviewOutput(devices, port=args.port)
    fps = args.fps or profile.fps
    engine = Engine(devices, theme.render, params, signals, [out], fps=fps)

    def ready():
        print(f"{profile.name} ({profile.theme}) at {fps:g} fps -> {out.url}   Ctrl+C to stop")
        if args.open:
            webbrowser.open(out.url)

    try:
        engine.run(duration=args.duration, on_ready=ready)
    except OSError as e:
        print(f"couldn't start preview on port {args.port}: {e}", file=sys.stderr)
        return 1
    print(f"stopped after {engine.ticks} frames")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="illuminate", description="Audio-reactive lighting for a Lian Li PC.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list profiles, themes, signals, outputs and devices").set_defaults(fn=cmd_list)
    r = sub.add_parser("run", help="run a profile")
    r.add_argument("profile")
    r.add_argument("--output", "-o", default="preview", choices=[*OUTPUTS, *PLANNED])
    r.add_argument("--fps", type=float, help="override the profile's frame rate")
    r.add_argument("--port", type=int, default=8765, help="preview port (default 8765)")
    r.add_argument("--duration", type=float, help="stop after this many seconds")
    r.add_argument("--open", action="store_true", help="open the preview in the default browser")
    r.set_defaults(fn=cmd_run)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
