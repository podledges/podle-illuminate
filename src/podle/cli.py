"""`illuminate list` and `illuminate run <profile> --output preview`."""

from __future__ import annotations

import argparse
import sys
import time
import webbrowser

from podle.config import list_profiles, load_devices, load_profile
from podle.engine import Engine
from podle.outputs import OUTPUTS, PLANNED, PreviewOutput
from podle.reactions import compose, list_reactions, make_reaction
from podle.signals import SIGNALS, make_signal
from podle.themes import build_params, list_themes, load_theme


def cmd_list(args) -> int:
    print("profiles:", ", ".join(list_profiles()) or "(none)")
    print("themes:  ", ", ".join(list_themes()))
    print("signals: ", ", ".join(SIGNALS))
    print("reactions:", ", ".join(list_reactions()))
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
    reactions = [make_reaction(r, devices) for r in profile.reactions]
    render = compose(theme.render, reactions)

    out = PreviewOutput(devices, port=args.port)
    fps = args.fps or profile.fps
    engine = Engine(devices, render, params, signals, [out], fps=fps)

    def ready():
        extra = f" + {', '.join(r['type'] for r in profile.reactions)}" if reactions else ""
        print(f"{profile.name} ({profile.theme}{extra}) at {fps:g} fps -> {out.url}   Ctrl+C to stop")
        if args.open:
            webbrowser.open(out.url)

    try:
        engine.run(duration=args.duration, on_ready=ready)
    except OSError as e:
        print(f"couldn't start preview on port {args.port}: {e}", file=sys.stderr)
        return 1
    print(f"stopped after {engine.ticks} frames")
    return 0


def _bar(x: float, width: int = 20) -> str:
    n = int(round(min(max(x, 0.0), 1.0) * width))
    return "#" * n + "." * (width - n)


def cmd_monitor(args) -> int:
    """Print live signal values, to tune profiles and find .exe names for apps.toml."""
    names = args.signals or ["audio", "app_audio", "focus"]
    signals = [make_signal(n) for n in names]
    started = []
    try:
        for s in signals:
            s.start()
            started.append(s)
        end = None if args.duration is None else time.perf_counter() + args.duration
        while end is None or time.perf_counter() < end:
            lines = []
            for s in signals:
                header = s.name
                if getattr(s, "device_name", ""):
                    header += f"  ({s.device_name})"
                if getattr(s, "error", ""):
                    header += f"  ERROR {s.error}"
                if hasattr(s, "current"):
                    header += f"  focused: {s.current or '?'}"
                lines.append(header)
                for k, v in s.read().items():
                    shown = f"{v:6.1f}" if k == "bpm" else f"{v:6.2f}"
                    lines.append(f"  {k:<14} {shown}  {'' if k == 'bpm' else _bar(v)}")
                sessions = getattr(s, "sessions", None)
                if sessions:
                    lines.append("  playing: " + ", ".join(f"{exe} {p:.2f}" for exe, p in sorted(sessions.items())))
            if args.once:
                print("\n".join(lines))
                break
            print("\x1b[H\x1b[J" + "\n".join(lines) + "\n\nCtrl+C to stop", flush=True)
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    except ImportError as e:
        print(f"missing package: {e.name}. Run: pip install -e .", file=sys.stderr)
        return 1
    finally:
        for s in started:
            s.stop()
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
    m = sub.add_parser("monitor", help="show live signal values (default: audio app_audio focus)")
    m.add_argument("signals", nargs="*", help=f"any of: {', '.join(SIGNALS)}")
    m.add_argument("--duration", type=float, help="stop after this many seconds")
    m.add_argument("--once", action="store_true", help="print one snapshot and exit")
    m.set_defaults(fn=cmd_monitor)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
