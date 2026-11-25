"""`illuminate list` and `illuminate run <profile> --output preview`."""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import webbrowser

from podle.config import list_profiles, load_devices, load_profile
from podle.engine import Engine
from podle.outputs import OUTPUTS, PLANNED, PreviewOutput, WirelessOutput
from podle.reactions import compose, list_reactions, make_reaction
from podle.signals import SIGNALS, make_signal
from podle.themes import build_params, list_themes, load_theme


_LCONNECT_STOP = r"""
$podleWatcher = $false
$podleService = $false
$podleGui = $false
if ((Get-Service LConnectServiceWatcher -ErrorAction SilentlyContinue).Status -eq "Running") {
    Stop-Service LConnectServiceWatcher
    $podleWatcher = $true
}
if ((Get-Service LConnectService -ErrorAction SilentlyContinue).Status -eq "Running") {
    Stop-Service LConnectService
    $podleService = $true
}
foreach ($podleProc in @(Get-Process "L-Connect*" -ErrorAction SilentlyContinue)) {
    try {
        Stop-Process -Id $podleProc.Id -Force -ErrorAction Stop
        if ($podleProc.ProcessName -eq "L-Connect 3") { $podleGui = $true }
        if ($podleProc.ProcessName -eq "L-Connect-Service") { $podleService = $true }
        if ($podleProc.ProcessName -eq "L-Connect-Service-Watcher") { $podleWatcher = $true }
    } catch { }
}
Start-Sleep -Seconds 1
"""
_LCONNECT_RESTORE = r"""
if ($podleService) { Start-Service LConnectService -ErrorAction Continue }
if ($podleWatcher) { Start-Service LConnectServiceWatcher -ErrorAction Continue }
if ($podleGui) { Start-Process "C:\Program Files\Lian-Li\L-Connect 3\L-Connect 3.exe" -ErrorAction Continue }
"""
_POWERSHELL = ("powershell.exe", "-NoProfile", "-NonInteractive", "-Command")
_HANDOFF_TIMEOUT_S = 180.0
_SERVE_LOCK = Path(tempfile.gettempdir()) / "podle-serve.lock"


def _wireless_mode(args) -> tuple[bool, bool]:
    """The two wireless switches of `illuminate serve`: validate the packets, and really send them."""
    return not args.preview_only, not (args.preview_only or args.dry_run)


@contextmanager
def _only_one_serve(enabled: bool):
    """One real-lights `illuminate serve` at a time, so a second can never take them from a live run.

    Only a run that really sends hands L-Connect over and owes it a restore, so only that one is
    exclusive: `--preview-only` and `--dry-run` sites reach no dongle and may sit alongside it.
    The claim is an open file handle, so Windows and POSIX both drop it when the holder dies,
    however it dies - a crashed run never locks the next one out, and no way out of the block
    can leak it. Which call takes it follows the locking module this interpreter actually has,
    so a test that says it is on Windows still locks for real; those point `_SERVE_LOCK`
    somewhere private instead.
    """
    if not enabled:
        yield
        return
    handle = os.open(_SERVE_LOCK, os.O_RDWR | os.O_CREAT)
    try:
        try:
            try:
                import fcntl
            except ImportError:  # Windows, where msvcrt locks the same first byte
                import msvcrt

                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise RuntimeError("another illuminate serve is already running; stop it first") from e
        yield
    finally:
        os.close(handle)


def _ps_literal(value) -> str:
    """A PowerShell single-quoted string; doubling the apostrophe is its only escape."""
    return "'" + str(value).replace("'", "''") + "'"


def _handoff_script(ready: Path, failure: Path, pid: int) -> str:
    """The whole privileged side of a run: stop L-Connect, report, then put it back at the end.

    The stop records each service and the window as it takes that one down, and the restore
    starts only what is recorded, so a stop that throws partway puts back exactly the steps that
    had already succeeded and leaves anything it never reached alone - no duplicate window over
    a live one, and a service process force-killed out of a transitional state still comes back.
    `Wait-Process` is what makes one consent enough, and the restore runs on both ways out of the
    stop: past it, L-Connect comes back whatever becomes of us - Ctrl+C, a closed console, a
    kill, or a handshake directory deleted out from under the helper. Reporting the reason is
    best-effort precisely so that it can never cost the restore.
    """
    return (
        '$ErrorActionPreference = "Stop"\n'
        f"try {{{_LCONNECT_STOP}}} catch {{\n"
        f"$_ | Out-String | Set-Content -LiteralPath {_ps_literal(failure)}"
        " -ErrorAction SilentlyContinue\n"
        f"{_LCONNECT_RESTORE}exit 1\n"
        "}\n"
        "try {\n"
        f"New-Item -ItemType File -Path {_ps_literal(ready)} -ErrorAction SilentlyContinue"
        " | Out-Null\n"
        f"Wait-Process -Id {pid} -ErrorAction SilentlyContinue\n"
        f"}} finally {{{_LCONNECT_RESTORE}}}\n"
    )


def _start_elevated_handoff(ready: Path, failure: Path, pid: int) -> None:
    """Ask for administrator access once and leave the helper running; we stay unelevated."""
    script = _handoff_script(ready, failure, pid)
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    outer = (
        '$ErrorActionPreference = "Stop"\n'
        "Start-Process powershell -Verb RunAs -WindowStyle Hidden -ArgumentList "
        f"'-NoProfile','-NonInteractive','-EncodedCommand',{_ps_literal(encoded)}\n"
    )
    try:
        subprocess.run([*_POWERSHELL, outer], check=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"couldn't stop L-Connect: powershell exited {e.returncode}") from e
    except OSError as e:
        raise RuntimeError(f"couldn't stop L-Connect: {e}") from e


def _await_handoff(ready: Path, failure: Path, timeout: float = _HANDOFF_TIMEOUT_S) -> None:
    """Block until the helper owns L-Connect, so nothing opens the dongle while it is still held."""
    deadline = time.perf_counter() + timeout
    while True:
        if ready.exists():
            return
        if failure.exists():
            reason = failure.read_text(encoding="utf-8", errors="replace").strip()
            raise RuntimeError(f"couldn't stop L-Connect: {reason or 'the elevated script failed'}")
        if time.perf_counter() >= deadline:
            raise RuntimeError(f"couldn't stop L-Connect: no answer within {timeout:g} s")
        time.sleep(0.1)


def _lconnect_handoff(enabled: bool) -> None:
    """Hand the dongle over for the life of this process, at the cost of one consent prompt.

    Nothing of L-Connect running means nothing to hand over, so there is no helper and no
    prompt - and nothing this run would owe a restore. The same probe already decides whether
    `UsbTransport.open` will accept the dongle at all. Nothing to drive ends the run even
    earlier: dongles are countable while L-Connect still owns them, so a run that could never
    have reached one says so before it spends a consent prompt and pauses the fan and pump
    curves on its way to failing anyway.
    """
    from podle.wireless.transport import UsbTransport, running_lconnect_processes

    if not enabled or sys.platform != "win32" or not running_lconnect_processes():
        return
    UsbTransport.require_senders()
    print("Closing L-Connect...")
    with tempfile.TemporaryDirectory() as tmp:
        ready, failure = Path(tmp) / "ready", Path(tmp) / "error.txt"
        _start_elevated_handoff(ready, failure, os.getpid())
        _await_handoff(ready, failure)
    print("L-Connect is paused; it comes back on its own when this process ends.")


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
    _, send = _wireless_mode(args)
    try:
        with _only_one_serve(send):
            return _serve(args)
    except RuntimeError as e:  # another serve already holds the lights
        print(f"error: {e}", file=sys.stderr)
        return 1


def _serve(args) -> int:
    from podle.control import Controller
    from podle.serve import SiteServer

    use_wireless, send = _wireless_mode(args)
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

        _lconnect_handoff(send)
        ctl.run(duration=args.duration, on_ready=ready)
    except KeyboardInterrupt:  # waiting on consent or on the handoff is still Ctrl+C-able
        print("stopped before the lights came up")
        return 0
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
    mode = v.add_mutually_exclusive_group()
    mode.add_argument("--preview-only", action="store_true",
                      help="run the site without wireless validation or output")
    mode.add_argument("--dry-run", action="store_true", help="validate wireless packets but send nothing")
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
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
