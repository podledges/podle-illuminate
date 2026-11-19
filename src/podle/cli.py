"""`illuminate list` and `illuminate run <profile> --output preview`."""

from __future__ import annotations

import argparse
import ctypes
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import time
import webbrowser

from podle.config import list_profiles, load_devices, load_profile
from podle.engine import Engine
from podle.outputs import OUTPUTS, PLANNED, PreviewOutput, WirelessOutput
from podle.reactions import compose, list_reactions, make_reaction
from podle.signals import SIGNALS, make_signal
from podle.themes import build_params, list_themes, load_theme


_LCONNECT_STOP = r"""
$ErrorActionPreference = "Stop"
Stop-Service LConnectServiceWatcher
Stop-Service LConnectService
Get-Process "L-Connect*" -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 1
"""
_LCONNECT_RESTORE = r"""
$ErrorActionPreference = "Stop"
Start-Service LConnectService
Start-Service LConnectServiceWatcher
Start-Process "C:\Program Files\Lian-Li\L-Connect 3\L-Connect 3.exe"
"""


def _on_windows() -> bool:
    return sys.platform == "win32"


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def _relaunch_elevated(argv: list[str]) -> int:
    params = subprocess.list2cmdline(["-m", "podle.cli", *argv, "--elevated"])
    result = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", sys.executable, params, str(Path.cwd()), 1
    )
    if result <= 32:
        raise RuntimeError(f"couldn't request administrator access (Windows error {result})")
    print("administrator access requested; continue in the elevated window")
    return 0


def _run_powershell(script: str, action: str) -> None:
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as e:
        raise RuntimeError(f"couldn't {action}: {e}") from e


@contextmanager
def _lconnect_handoff(enabled: bool):
    if not enabled or not _on_windows():
        yield
        return
    print("Closing L-Connect...")
    try:
        _run_powershell(_LCONNECT_STOP, "stop L-Connect")
        yield
    finally:
        print("Restoring L-Connect...")
        _run_powershell(_LCONNECT_RESTORE, "restore L-Connect")
        print("L-Connect is back in charge.")


def _serve_output_mode(args) -> tuple[bool, bool] | None:
    if args.preview_only:
        if args.dry_run or args.wireless or args.send:
            print("--preview-only cannot be combined with wireless options", file=sys.stderr)
            return None
        return False, False
    if args.dry_run and args.send:
        print("--dry-run cannot be combined with --send", file=sys.stderr)
        return None
    if args.dry_run or (args.wireless and not args.send):
        return True, False
    return True, True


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
    wanted = args.output or ["preview"]
    for o in wanted:
        if o in PLANNED:
            print(f"output {o!r} isn't built yet", file=sys.stderr)
            return 2
    if args.send and "wireless" not in wanted:
        print("--send only applies to --output wireless", file=sys.stderr)
        return 2
    devices = load_devices()
    profile = load_profile(args.profile)
    theme = load_theme(profile.theme)
    params = build_params(theme, devices, profile.palette, profile.params)
    signals = [make_signal(n) for n in profile.signals]
    reactions = [make_reaction(r, devices) for r in profile.reactions]
    render = compose(theme.render, reactions)

    outputs, preview, wireless = [], None, None
    if "preview" in wanted:
        preview = PreviewOutput(devices, port=args.port)
        outputs.append(preview)
    if "wireless" in wanted:
        # Own reaction instances: loop rendering must not disturb the live preview's smoothing state.
        loop_render = compose(theme.render, [make_reaction(r, devices) for r in profile.reactions])
        w = profile.wireless
        targets = args.targets.split(",") if args.targets else w.get("targets")
        wireless = WirelessOutput(
            devices, theme, loop_render, params,
            targets=targets, send=args.send, lcd=None if args.no_lcd else (profile.lcd or None),
            refresh_s=float(w.get("refresh_s", 4.0)), beats=int(w.get("beats", 8)),
            frames_per_beat=int(w.get("frames_per_beat", 6)),
        )
        outputs.append(wireless)

    fps = args.fps or profile.fps
    engine = Engine(devices, render, params, signals, outputs, fps=fps)
    if wireless is not None:
        wireless.bind_signals(engine.signal_values)

    def ready():
        extra = f" + {', '.join(r['type'] for r in profile.reactions)}" if reactions else ""
        print(f"{profile.name} ({profile.theme}{extra}) at {fps:g} fps   Ctrl+C to stop")
        if preview is not None:
            print(f"  preview  -> {preview.url}")
            if args.open:
                webbrowser.open(preview.url)
        if wireless is not None:
            mode = "SENDING to hardware" if args.send else "dry run (add --send to light the PC)"
            names = ", ".join(d.name for d in wireless.devices)
            lcd = " + LCD" if wireless.lcd is not None else ""
            print(f"  wireless -> {names}{lcd}   {mode}")

    try:
        engine.run(duration=args.duration, on_ready=ready)
    except OSError as e:
        print(f"couldn't start output: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:  # e.g. L-Connect still running, dongle not found
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"stopped after {engine.ticks} frames")
    if wireless is not None:
        s = wireless.stats
        print(f"wireless: {s.uploads} loop uploads (last {s.last_upload_ms:.0f} ms, bpm {s.last_bpm:g}), "
              f"{s.lcd_updates} LCD updates, {len(s.errors)} errors")
        for e in s.errors:
            print(f"  ! {e}", file=sys.stderr)
    return 0


def cmd_serve(args) -> int:
    """The control site: one engine, switch profiles and set brightness/speed live from the browser."""
    from podle.control import Controller
    from podle.serve import SiteServer

    output_mode = _serve_output_mode(args)
    if output_mode is None:
        return 2
    use_wireless, send = output_mode
    devices = load_devices()
    ctl = Controller(devices, fps=args.fps, lcd=not args.no_lcd)
    preview = PreviewOutput(devices, serve=False)
    ctl.engine.outputs.append(preview)
    site = SiteServer(ctl, preview, host=args.host, port=args.port)
    target_override = args.targets.split(",") if args.targets else None

    try:
        ctl.switch(args.profile)
        if use_wireless:
            w = ctl.profile.wireless
            targets = target_override if target_override is not None else w.get("targets")
            wireless = WirelessOutput(
                devices, ctl.theme, ctl.loop_render, ctl.wireless_params(),
                targets=targets, send=send, lcd=None if args.no_lcd else (ctl.profile.lcd or None),
                refresh_s=float(w.get("refresh_s", 4.0)), beats=int(w.get("beats", 8)),
                frames_per_beat=int(w.get("frames_per_beat", 6)),
            )
            ctl.attach_wireless(wireless, targets=target_override)
        if send and _on_windows() and not args.elevated and not _is_admin():
            return _relaunch_elevated(args.argv)

        def ready():
            if ctl.wireless is not None:
                ctl.wireless.upload_current()
            site.open()
            print(f"control site -> {site.url}   ({ctl.profile.name}, {args.fps:g} fps)   Ctrl+C to stop")
            if ctl.wireless is not None:
                mode = "SENDING to hardware" if send else "dry run (packets validated, nothing sent)"
                print(f"  wireless -> {', '.join(d.name for d in ctl.wireless.devices)}   {mode}")
            if args.open:
                webbrowser.open(site.url)

        with _lconnect_handoff(send):
            ctl.run(duration=args.duration, on_ready=ready)
    except OSError as e:
        print(f"couldn't start: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:  # e.g. L-Connect still running, dongle not found
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        site.close()
        ctl.close()
    print(f"stopped after {ctl.engine.ticks} frames")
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
    r.add_argument("--output", "-o", action="append", choices=[*OUTPUTS, *PLANNED],
                   help="preview (default) and/or wireless; repeat to use both")
    r.add_argument("--send", action="store_true", help="wireless: really send to the PC (L-Connect must be stopped)")
    r.add_argument("--targets", help="wireless: comma-separated device kinds/roles/names, e.g. pump,strimer")
    r.add_argument("--no-lcd", action="store_true", help="wireless: leave the HydroShift LCD (and pump speed) alone")
    r.add_argument("--fps", type=float, help="override the profile's frame rate")
    r.add_argument("--port", type=int, default=8765, help="preview port (default 8765)")
    r.add_argument("--duration", type=float, help="stop after this many seconds")
    r.add_argument("--open", action="store_true", help="open the preview in the default browser")
    r.set_defaults(fn=cmd_run)
    v = sub.add_parser(
        "serve",
        help="run the control site and drive the real lights by default",
        description="Run the control site and drive the real lights by default.",
    )
    v.add_argument("profile", nargs="?", default="sakura-frost", help="profile to start with (default sakura-frost)")
    v.add_argument("--preview-only", action="store_true", help="run the site without wireless validation or output")
    v.add_argument("--dry-run", action="store_true", help="validate wireless packets but send nothing")
    v.add_argument(
        "--wireless", action="store_true",
        help="compatibility dry run; combine with --send for the previous real-hardware command",
    )
    v.add_argument("--send", action="store_true", help="send to real hardware (the default)")
    v.add_argument("--elevated", action="store_true", help=argparse.SUPPRESS)
    v.add_argument("--targets", help="wireless: comma-separated device kinds/roles/names, e.g. pump,strimer")
    v.add_argument("--no-lcd", action="store_true", help="wireless: leave the HydroShift LCD (and pump speed) alone")
    v.add_argument("--fps", type=float, default=30.0, help="frame rate (default 30)")
    v.add_argument("--host", default="127.0.0.1",
                   help="bind address; 0.0.0.0 exposes the site and API to the LAN, with no "
                        "authentication (default 127.0.0.1, this PC only)")
    v.add_argument("--port", type=int, default=8765, help="site port (default 8765)")
    v.add_argument("--duration", type=float, help="stop after this many seconds")
    v.add_argument("--open", action="store_true", help="open the site in the default browser")
    v.set_defaults(fn=cmd_serve)
    m = sub.add_parser("monitor", help="show live signal values (default: audio app_audio focus)")
    m.add_argument("signals", nargs="*", help=f"any of: {', '.join(SIGNALS)}")
    m.add_argument("--duration", type=float, help="stop after this many seconds")
    m.add_argument("--once", action="store_true", help="print one snapshot and exit")
    m.set_defaults(fn=cmd_monitor)
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = p.parse_args(raw_argv)
    args.argv = raw_argv
    try:
        return args.fn(args)
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
