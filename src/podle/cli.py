"""`illuminate list | run | serve | monitor | doctor | inventory | check-dongle | screens`."""

from __future__ import annotations

import argparse
import sys
import time
import webbrowser
from pathlib import Path

from podle.config import catalog_profile_path, list_profiles, load_devices, load_profile
from podle.engine import Engine
from podle.outputs import OUTPUTS, PLANNED, PreviewOutput, WirelessOutput
from podle import reactivity
from podle.reactions import list_reactions
from podle.screens.sensors import Sensors
from podle.signals import SIGNALS, make_signal
from podle.themes import build_params, list_themes, load_theme
from podle.wireless import registry
from podle.wireless.aio import DEFAULT_PUMP_CODE
from podle.wireless.effect import QUANTIZE_BITS


def _unavailable_line(unavailable: dict[str, str]) -> str:
    """What a degraded start leaves dark, and why. A start that drops devices must say so."""
    return "; ".join(f"{name}: {why}" for name, why in unavailable.items())


def _colour_depth_line(colour_bits: dict[str, int]) -> str:
    """Which devices had to give up colour depth to fit the loop cap, or "" if none did."""
    thin = {name: bits for name, bits in colour_bits.items() if bits < QUANTIZE_BITS}
    if not thin:
        return ""
    where = ", ".join(f"{name} {bits}-bit" for name, bits in thin.items())
    return f"  colour depth -> {where} (the loop did not fit at {QUANTIZE_BITS}-bit)"


def _pump_screen_lines(wireless, sensors) -> list[str]:
    """What the pump's screen shows and the pump speed that comes with it; empty when this run sends neither."""
    code = wireless.display_pump_code
    if code is None:
        return []
    speed = "about 3000 rpm" if code == DEFAULT_PUMP_CODE else f"code {code}"
    shows = "the profile's [lcd]" if wireless.lcd_cfg else "live readings in the profile's colours"
    does = (f"{shows}; pump held at {speed}" if wireless.send_for_real
            else f"dry run, nothing sent; a real run would show {shows} and hold the pump at {speed}")
    lines = [f"  pump screen -> {does} (--no-lcd leaves both alone)"]
    if not wireless.lcd_cfg and sensors is not None:
        lines += [f"  pump screen -> page left out: {note}" for note in sensors.notes]
    return lines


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
    react = reactivity.plan(profile, theme, args.react)
    signals = [make_signal(n) for n in react.signals]
    render = react.render(devices)

    outputs, preview, wireless, sensors = [], None, None, None
    if "preview" in wanted:
        preview = PreviewOutput(devices, port=args.port)
        outputs.append(preview)
    if "wireless" in wanted:
        loop_render = react.render(devices, loop=True)
        w = react.wireless
        targets = args.targets.split(",") if args.targets else w.get("targets")
        sensors = None if args.no_lcd else Sensors()
        wireless = WirelessOutput(
            devices, theme, loop_render, params, registry_source=registry.select(args.registry),
            targets=targets, send=args.send, lcd=None if args.no_lcd else (profile.lcd or None),
            leave_pump=args.no_lcd, readings=sensors.read if sensors is not None else None,
            refresh_s=float(w.get("refresh_s", 4.0)), beats=int(w.get("beats", 8)),
            frames_per_beat=int(w.get("frames_per_beat", 6)), watch=react.watch,
        )
        outputs.append(wireless)

    fps = args.fps or profile.fps
    engine = Engine(devices, render, params, signals, outputs, fps=fps)
    if wireless is not None:
        wireless.bind_signals(engine.signal_values)

    def ready():
        print(f"{profile.name} ({profile.theme}, reactivity {react.mode}) at {fps:g} fps   Ctrl+C to stop")
        if preview is not None:
            print(f"  preview  -> {preview.url}")
            if args.open:
                webbrowser.open(preview.url)
        if wireless is not None:
            mode = "SENDING to hardware" if args.send else "dry run (add --send to light the PC)"
            names = ", ".join(d.name for d in wireless.devices)
            lcd = " + LCD" if wireless.lcd is not None else ""
            print(f"  wireless -> {names}{lcd}   {mode}")
            for line in _pump_screen_lines(wireless, sensors):
                print(line)
            if wireless.unavailable:
                print(f"  not driven -> {_unavailable_line(wireless.unavailable)}")

    try:
        if sensors is not None:
            sensors.start()
        engine.run(duration=args.duration, on_ready=ready)
    except OSError as e:
        print(f"couldn't start output: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:  # e.g. L-Connect still running, dongle not found
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if sensors is not None:
            sensors.stop()
    print(f"stopped after {engine.ticks} frames")
    if wireless is not None:
        s = wireless.stats
        print(f"wireless: {s.uploads} loop uploads (last {s.last_upload_ms:.0f} ms, bpm {s.last_bpm:g}), "
              f"{s.lcd_updates} LCD updates, {len(s.errors)} errors")
        line = _colour_depth_line(s.colour_bits)
        if line:
            print(line)
        for e in s.errors:
            print(f"  ! {e}", file=sys.stderr)
    return 0


def cmd_check_dongle(args) -> int:
    """Is there an RF sender here to drive? Exit 0 if so, 1 with the reason if not.

    Enumeration claims nothing, so this answers the same while L-Connect still owns the dongle -
    which is what lets `scripts/lights.ps1` ask before it takes anything away from the user.
    """
    from podle.wireless.transport import UsbTransport

    try:
        senders = UsbTransport.require_senders()
    except (ImportError, OSError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"RF sender dongle found ({len(senders)})")
    return 0


def cmd_check_launch(args) -> int:
    """Validate the very same checkout, profile and registry before requesting elevation."""
    import socket

    from podle.config import home
    from podle.launch import LaunchStore, resolve

    if args.root is not None:
        root = Path(args.root).resolve()
        if home().resolve() != root or Path(__file__).resolve().parents[2] != root:
            raise ValueError("the venv does not import PodleIlluminate from this checkout; reinstall it here")
    store = LaunchStore()
    try:
        saved = store.read()
    except ValueError:
        if args.profile is None:
            raise
        saved = None  # an explicit manual choice can still run without overwriting damaged state
    slug = resolve(args.profile, saved)
    load_theme(load_profile(catalog_profile_path(slug)).theme)
    if args.registry is not None and not registry.select(args.registry).load():
        raise ValueError("the selected registry has no bindings; check the L-Connect inventory")
    if args.host is not None:
        with socket.socket() as probe:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind((args.host, args.port))
            except OSError:
                raise ValueError("control address is unavailable or already in use; stop the other site first") from None
    print(f"launch profile -> {slug}")
    return 0


def _screen_manager(screens, send: bool, sensors: Sensors | None = None, library=None, *, cooler_live: bool = False,
                    temporary_image: bool = False):
    """A ScreenManager for these screens, or an error naming what is missing (Pillow)."""
    from podle.outputs.tl_lcd import ScreenManager
    from podle.screens.render import pillow_available

    if not pillow_available():
        raise RuntimeError('the screens need Pillow: pip install -e ".[screens]"')
    return ScreenManager(
        screens,
        send=send,
        cooler_live=cooler_live,
        sensors=sensors,
        library=library,
        temporary_image=temporary_image,
    )


def _chosen_screens(image: str | None, *, include_h2s: bool = False, library=None) -> list:
    """devices.toml's screens with the picture and placement each shows in Photo.

    `--image` wins for every screen, at the default fit; else each screen's pick from the site's
    picture library; else `image` in state/screens.toml (`podle.screens.library.chosen`).
    """
    from podle.config import load_screens, media_screens, screen_image
    from podle.screens.library import chosen

    loader = media_screens if include_h2s else load_screens
    if image is not None:
        return chosen(loader(), screen_image(image))
    return chosen(loader(image=screen_image()), library=library)


def _pick_screens(args) -> list:
    from podle.config import load_screens

    # Only Photo shows a picture, so only Photo reads which one.
    screens = _chosen_screens(args.image) if args.mode == "photo" else load_screens()
    if not screens:
        raise ValueError("devices.toml lists no [[screen]]")
    if args.serial:
        wanted = args.serial.upper()
        picked = [s for s in screens if s.serial == wanted]
        if not picked:
            raise ValueError(f"no [[screen]] with serial {args.serial} in devices.toml")
        return picked
    if args.send:
        raise ValueError("--send drives one screen at a time: name it with --serial")
    return screens


def cmd_screens_list(args) -> int:
    """The fan screens and optional H2S cooler screen attached over USB. Writes nothing."""
    from podle.config import h2s_usb_serial, load_screens
    from podle.outputs import h2s_lcd
    from podle.outputs.tl_lcd import _dispose, list_screens

    labels = {s.serial: s.label for s in load_screens()}
    try:
        found = list_screens()
    except (ImportError, OSError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        print(f"{len(found)} TL fan screen(s) attached")
        for serial, _ in found:
            print(f"  {serial or '(serial unreadable)':<18} {labels.get(serial or '', 'not in devices.toml')}")
        for serial, label in labels.items():
            if serial not in {s for s, _ in found}:
                print(f"  {serial:<18} {label}  (in devices.toml, not attached)")
    finally:
        for _, dev in found:
            _dispose(dev)

    # Separate H2S cooler inventory (1cbe:a034); read-only enumeration, never initializes or claims.
    pinned = h2s_usb_serial()
    try:
        h2s_found = h2s_lcd.list_h2s()
    except (ImportError, OSError, RuntimeError, ValueError) as e:
        print(f"error: HydroShift II LCD-S screen (USB 1cbe:a034): {e}", file=sys.stderr)
        return 1
    try:
        print(f"{len(h2s_found)} HydroShift II LCD-S screen(s) attached (USB 1cbe:a034)")
        for serial, _ in h2s_found:
            note = "pinned in state/screens.toml" if (serial and serial == pinned) else "not pinned in state/screens.toml"
            print(f"  {serial or '(serial unreadable)':<18} CPU cooler  ({note})")
        if pinned and pinned not in {s for s, _ in h2s_found}:
            print(f"  {pinned:<18} CPU cooler  (pinned in state/screens.toml, not attached)")
    finally:
        for _, dev in h2s_found:
            _dispose(dev)
    return 0


def _print_cooler_state(mgr) -> None:
    """The cooler has its own live gate, so its startup line comes from its own worker, not from --send."""
    for w in mgr.workers.values():
        s = w.status
        if s.kind == "h2s":
            state = "SENDING" if s.sending else "dry run" if s.available else f"unavailable: {s.unavailable_reason}"
            print(f"  cooler screen -> {state}")


def cmd_screens_phone(args) -> int:
    """A phone-facing upload/preview/pick page, separate from `illuminate serve`.

    The control site's picture library stays loopback-only. This command binds this PC's Tailscale
    IPv4 address (never every interface) on its own port, prints a URL that already holds a
    per-launch secret, and drives one screen at a time over USB.
    Lighting and L-Connect are not involved.
    """
    from podle.config import media_screens
    from podle.screens.library import ScreenLibrary, chosen
    from podle.screens.phone import PhoneServer, new_secret, tailscale_ipv4

    host = tailscale_ipv4()
    if host is None:
        print(
            "error: no Tailscale address found; the phone page binds only to the address `tailscale ip -4` reports. "
            "Turn Tailscale on (install it, sign in, connect) and check that `tailscale ip -4` prints an address.",
            file=sys.stderr,
        )
        return 1
    screens = chosen(media_screens())
    if not screens:
        print("error: devices.toml lists no [[screen]]", file=sys.stderr)
        return 1
    try:
        mgr = _screen_manager(screens, send=args.send, library=ScreenLibrary())
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    secret = new_secret()
    site = PhoneServer(mgr, secret, host=host, port=args.port)
    try:
        mgr.start()
        site.open()
        mode = "SENDING to the named screen" if args.send else "dry run (frames built and checked, nothing sent)"
        print(f"screens phone -> {site.url}")
        fans = sum(1 for w in mgr.workers.values() if w.status.kind == "tl")
        print(f"  {fans} fan screen(s)   {mode}")
        _print_cooler_state(mgr)
        print("  open that URL on the phone; it is this launch only")
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print()
            return 0
    except OSError as e:
        print(f"couldn't start: {e}", file=sys.stderr)
        return 1
    finally:
        site.close()
        mgr.close()


def cmd_screens_home_assistant(args) -> int:
    """Make the key that lets Home Assistant list, play, stop and add screen media. Never prints it."""
    from podle.screens import home_assistant

    path = home_assistant.key_path()
    if args.new or home_assistant.load_key(path) is None:
        home_assistant.create_key(path)
        print(f"wrote a new key: {path}")
    else:
        print(f"the key is already there: {path}   (--new replaces it)")
    print(f"  copy that file into Home Assistant's packages folder as {path.name}, beside the package")
    print("  then restart `illuminate serve --screens` and Home Assistant (docs/home-assistant.md)")
    return 0


def _start_phone(screens):
    """The phone page over `serve`'s own screens, or None with the reason printed: the lights never wait for it."""
    from podle.screens.phone import PhoneServer, new_secret, tailscale_ipv4

    host = tailscale_ipv4()
    if host is None:
        print("  edit page -> off: `tailscale ip -4` reports no address; turn Tailscale on and restart", file=sys.stderr)
        return None
    page = PhoneServer(screens, new_secret(), host=host)
    try:
        page.open()
    except OSError as e:
        print(f"  edit page -> off: {e}", file=sys.stderr)
        return None
    print(f"  edit page -> {page.edit_url}   (your own Tailscale devices only)")
    return page


def cmd_screens_show(args) -> int:
    """Show the photo, identify card or stats on the screens. Dry run unless --send (then one --serial only)."""
    screens = _pick_screens(args)
    try:
        mgr = _screen_manager(screens, send=args.send, sensors=Sensors() if args.mode == "stats" else None)
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    mode = "SENDING to the screen" if args.send else "dry run (frames built and checked, nothing sent)"
    print(f"{args.mode} -> {', '.join(f'{s.label} ({s.serial})' for s in screens)}   {mode}")
    try:
        mgr.start()
        mgr.set_mode(args.mode, [s.serial for s in screens])
        end = time.monotonic() + (args.duration if args.mode == "stats" else 0.0)
        for w in mgr.workers.values():
            w.wait_idle(5.0)
        while time.monotonic() < end:
            time.sleep(0.2)
        for w in mgr.workers.values():
            w.wait_idle(5.0)
        state = mgr.state()
    except KeyboardInterrupt:
        state = mgr.state()
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        mgr.close()
    for note in state["notes"]:
        print(f"  note: {note}")
    failed = False
    for s in state["screens"]:
        line = f"  {s['label']} ({s['serial']}): {s['frames']} frame(s)"
        if s["frames"]:
            line += f", last {s['last_ms']} ms"
        if s["error"]:
            line += f"   ERROR {s['error']}"
            failed = True
        print(line)
    return 1 if failed else 0


def _cooling_refusal(args) -> str | None:
    """Why these cooling flags can't be used together, or None."""
    if args.cooling == "disabled":
        if args.fan_reference is not None or args.cooling_heartbeat is not None:
            return "--fan-reference and --cooling-heartbeat only apply with --cooling fixed-full"
        return None
    if args.preview_only:
        return "--cooling needs the wireless output, which --preview-only leaves out"
    if args.no_lcd:
        return "--cooling manages the pump speed, which --no-lcd promises to leave alone"
    if args.cooling_replay is not None:
        return "--cooling and --cooling-replay both fill the Cooling panel; pick one"
    if args.fan_reference is None:
        return "--cooling needs --fan-reference, L-Connect's captured fan commands (docs/cooling.md)"
    return None


def _cooling_reference(args, send: bool):
    """The proven fan map and the inventory it belongs to. Raises before anything is opened."""
    from podle.cooling.fan_reference import compare, load_captures, require_live
    from podle.cooling.loop import read_inventories

    snap, *live = read_inventories(args.registry)
    ref_map = compare(load_captures(args.fan_reference), snap)
    for other in live:
        ref_map.check_current(other)
    if send:
        require_live(ref_map)
    return ref_map, snap


def cmd_serve(args) -> int:
    """The control site: one engine, switch profiles and set brightness/speed live from the browser.

    Drives the real lights unless `--preview-only` or `--dry-run` says otherwise, and expects
    L-Connect to have been handed over already - `scripts/lights.ps1` is what does that.
    """
    from podle.control import Controller
    from podle.launch import LaunchStore, resolve
    from podle.screens import home_assistant
    from podle.screens.library import ScreenLibrary
    from podle.serve import SiteServer

    use_wireless = not args.preview_only
    send = use_wireless and not args.dry_run
    refusal = _cooling_refusal(args)
    if refusal is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return 2
    cooling = None
    if args.cooling != "disabled":
        try:
            cooling = _cooling_reference(args, send)
        except (OSError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    store = LaunchStore()
    try:
        saved = store.read()
    except ValueError as e:
        print(f"launch settings: {e}", file=sys.stderr)
        saved = None
    slug = resolve(args.profile, saved)
    library = ScreenLibrary()
    sensors = Sensors()  # one reader for the pump screen and the USB screens, started only if one of them is on
    devices = load_devices()
    ctl = Controller(devices, fps=args.fps, lcd=not args.no_lcd)
    if args.image is not None and not args.screens:
        print("error: --image only applies with --screens", file=sys.stderr)
        return 2
    if args.phone and not args.screens:
        print("error: --phone only applies with --screens", file=sys.stderr)
        return 2
    phone = None
    stop_watcher = None
    stop_finished = None
    try:
        ha_key = home_assistant.load_key(home_assistant.key_path())
    except ValueError as e:  # no access for Home Assistant, but the lights still run
        print(f"home assistant screens -> off: {e}", file=sys.stderr)
        ha_key = None
    if args.screens or library.has_state():
        from podle.config import media_screens

        try:
            screens = _chosen_screens(args.image, include_h2s=True, library=library)
        except (ValueError, OSError) as e:
            if args.image is not None:
                print(f"error: {e}", file=sys.stderr)
                return 1
            print("screen picks unavailable; check picks.json and screens.toml locally", file=sys.stderr)
            try:
                screens = media_screens()
            except (ValueError, OSError):
                from podle.config import load_screens

                try:
                    screens = load_screens()  # malformed cooler pin: do not arm the cooler
                except (ValueError, OSError):
                    screens = None
        if screens is not None:
            try:
                ctl.screens = _screen_manager(
                    screens, send=send, sensors=sensors, library=library, cooler_live=not args.no_lcd,
                    temporary_image=args.image is not None,
                )
            except RuntimeError as e:
                print(f"screens unavailable: {e}", file=sys.stderr)
        if ctl.screens is None and args.screens:
            return 1
    if args.cooling_replay is not None:
        from podle.cooling.replay import ReplayView, demo_trace, load_trace

        ctl.cooling = ReplayView(demo_trace() if args.cooling_replay == "demo" else load_trace(args.cooling_replay))
    preview = PreviewOutput(devices, serve=False)
    ctl.engine.outputs.append(preview)
    site = SiteServer(ctl, preview, host=args.host, port=args.port, ha_key=ha_key)
    target_override = args.targets.split(",") if args.targets else None

    try:
        ctl.prepare_launch(slug, args.react or "off")
        site.bind()  # reserve the port, but accept no edits or persist anything yet
        if use_wireless and not args.no_lcd:
            sensors.start()
        if use_wireless:
            w = ctl.react.wireless
            targets = target_override if target_override is not None else w.get("targets")
            wireless = WirelessOutput(
                devices, ctl.theme, ctl.loop_render, ctl.wireless_params(),
                registry_source=registry.select(args.registry),
                targets=targets, send=send, lcd=None if args.no_lcd else (ctl.profile.lcd or None),
                leave_pump=args.no_lcd, readings=None if args.no_lcd else sensors.read,
                refresh_s=float(w.get("refresh_s", 4.0)), beats=int(w.get("beats", 8)),
                frames_per_beat=int(w.get("frames_per_beat", 6)), watch=ctl.react.watch,
            )
            ctl.attach_wireless(wireless, targets=target_override)
            if cooling is not None:
                from podle.cooling.loop import CoolingLoop, SimulatedReceiver, read_inventories

                ref_map, snap = cooling
                receiver = SimulatedReceiver(snap)

                def reread():
                    found = read_inventories(args.registry)
                    receiver.follow(found[0])
                    return found

                wireless.manage_cooling(ref_map.check_payload)
                ctl.cooling = CoolingLoop(
                    ref_map, snap, {d.mac.lower(): d.name for d in devices}, receiver,
                    wireless.write_cooling, inventories=reread, heartbeat=args.cooling_heartbeat,
                )
                ctl.engine.outputs.append(ctl.cooling)  # after the wireless output: opened last, closed first

        def ready():
            nonlocal phone, stop_watcher, stop_finished
            if ctl.wireless is not None:
                ctl.wireless.upload_current()
            if ctl.screens is not None:
                ctl.screens.start()
                try:
                    ctl.screens.restore()
                except (ValueError, OSError) as e:
                    print(f"screen settings: {e}", file=sys.stderr)
                if any(w.status.media_error for w in ctl.screens.workers.values()):
                    print("screen settings: some screens could not be restored; see the control site", file=sys.stderr)

            def save_profile(profile):
                if send:
                    store.save(profile)

            try:
                save_profile(slug)
            except ValueError as e:
                print(f"launch settings: {e}", file=sys.stderr)
            ctl.save_profile = save_profile
            if args.phone and ctl.screens is not None:
                phone = _start_phone(ctl.screens)
            site.start()
            if args.stop_file is not None:
                import threading

                stop_finished = threading.Event()

                def observe_stop():
                    while not stop_finished.wait(0.2):
                        if args.stop_file.is_file():
                            ctl.engine.stop()
                            return

                stop_watcher = threading.Thread(target=observe_stop, name="podle-stop-request", daemon=True)
                stop_watcher.start()
            print(f"control site -> {site.url}   ({ctl.profile.name}, {args.fps:g} fps)   Ctrl+C to stop")
            if ctl.wireless is not None:
                mode = "SENDING to hardware" if send else "dry run (packets validated, nothing sent)"
                print(f"  wireless -> {', '.join(d.name for d in ctl.wireless.devices)}   {mode}")
                if ctl.wireless.unavailable:
                    print(f"  not driven -> {_unavailable_line(ctl.wireless.unavailable)}")
                for line in _pump_screen_lines(ctl.wireless, sensors):
                    print(line)
            if ctl.screens is not None:
                fans = sum(1 for w in ctl.screens.workers.values() if w.status.kind == "tl")
                restored = sum(w.status.mode != "off" for w in ctl.screens.workers.values())
                print(f"  screens -> {fans} fan screen(s), {restored} restored   "
                      f"{'SENDING' if send else 'dry run'}")
                _print_cooler_state(ctl.screens)
                if ha_key is not None:
                    print("  home assistant -> can list, play, stop and add screen media with its key")
            if cooling is not None:
                print("  cooling  -> fixed-full, dry run against a simulated receiver; nothing reaches the fans or pump")
            elif ctl.cooling is not None:
                print(f"  cooling  -> replay of {ctl.cooling.name!r}, shown only; it controls no fan or pump")
            if args.open:
                webbrowser.open(site.url)

        ctl.run(duration=args.duration, on_ready=ready)
    except OSError as e:
        print(f"couldn't start: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:  # e.g. L-Connect still running, dongle not found
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if stop_watcher is not None:
            stop_finished.set()
            stop_watcher.join()
        site.close()
        if phone is not None:
            phone.close()
        ctl.close()
        sensors.stop()
    print(f"stopped after {ctl.engine.ticks} frames")
    if ctl.wireless is not None:
        line = _colour_depth_line(ctl.wireless.stats.colour_bits)
        if line:
            print(line)
    return 0


def cmd_doctor(args) -> int:
    """What this PC has, who owns it, and what would stop us driving it. Opens no device, writes nothing."""
    from podle import doctor

    try:
        devices = load_devices()
    except (FileNotFoundError, ValueError) as e:
        print(f"devices.toml: {e}", file=sys.stderr)
        devices = None
    findings = doctor.run(devices=devices)
    print(doctor.render(findings))
    return doctor.exit_code(findings)


def cmd_inventory_import(args) -> int:
    """Read L-Connect's saved registry (never a device) and write our snapshot of it atomically."""
    from pathlib import Path

    from podle.wireless import inventory

    target = Path(args.to) if args.to else inventory.snapshot_path()
    snap = inventory.build_snapshot(inventory.read_vendor_files(Path(args.source) if args.source else None))
    try:
        before = inventory.load_snapshot(target) if target.is_file() else None
    except ValueError as e:
        print(f"replacing an unreadable snapshot: {e}")
        before = None
    changes = inventory.diff(before, snap)
    if before is not None and not changes:
        print(f"{target} is already up to date ({len(snap.bindings)} devices); nothing written")
        return 0
    for line in changes:
        print(f"  {line}")
    if args.dry_run:
        print("dry run: nothing written")
        return 0
    inventory.write_snapshot(snap, target)
    print(f"wrote {target} ({len(snap.bindings)} devices, digest {snap.digest[:12]})")
    if before is not None:
        print("bindings changed: check which fan answers to which label again before trusting them")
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
                if hasattr(s, "status"):
                    status = s.status()
                    header += f"  [{status['state']}]"
                    if status.get("persona"):
                        header += f"  {status['persona']}"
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
    sub.add_parser(
        "check-dongle",
        help="exit 0 if an RF sender dongle is attached (safe while L-Connect is running)",
    ).set_defaults(fn=cmd_check_dongle)
    check = sub.add_parser("check-launch", help="read-only profile, checkout and optional registry/port preflight")
    check.add_argument("profile", nargs="?")
    check.add_argument("--root")
    check.add_argument("--registry", choices=registry.SOURCES)
    check.add_argument("--host")
    check.add_argument("--port", type=int, default=8877)
    check.set_defaults(fn=cmd_check_launch)
    r = sub.add_parser("run", help="run a profile")
    r.add_argument("profile")
    r.add_argument("--output", "-o", action="append", choices=[*OUTPUTS, *PLANNED],
                   help="preview (default) and/or wireless; repeat to use both")
    r.add_argument("--send", action="store_true", help="wireless: really send to the PC (L-Connect must be stopped)")
    r.add_argument("--targets", help="wireless: comma-separated device kinds/roles/names, e.g. pump,strimer")
    r.add_argument("--no-lcd", action="store_true", help="wireless: leave the HydroShift LCD (and pump speed) alone")
    r.add_argument("--registry", choices=registry.SOURCES, default="lconnect",
                   help="wireless: where the device bindings come from: lconnect (L-Connect's live file, default) "
                        "or snapshot (`illuminate inventory import`); Refresh re-reads the same one")
    r.add_argument("--react", choices=reactivity.MODES,
                   help="what the lights react to: off, music (the selected output device) or voice "
                        "(Podoodle and Liann); default: as the profile starts")
    r.add_argument("--fps", type=float, help="override the profile's frame rate")
    r.add_argument("--port", type=int, default=8877, help="preview port (default 8877)")
    r.add_argument("--duration", type=float, help="stop after this many seconds")
    r.add_argument("--open", action="store_true", help="open the preview in the default browser")
    r.set_defaults(fn=cmd_run)
    v = sub.add_parser(
        "serve",
        help="run the control site and drive the real lights by default",
        description="Run the control site and drive the real lights by default.",
    )
    v.add_argument("profile", nargs="?", help="installed profile (default: last confirmed choice)")
    mode = v.add_mutually_exclusive_group()
    mode.add_argument("--preview-only", action="store_true",
                      help="run the site without wireless validation or output")
    mode.add_argument("--dry-run", action="store_true", help="validate wireless packets but send nothing")
    v.add_argument("--targets", help="wireless: comma-separated device kinds/roles/names, e.g. pump,strimer")
    v.add_argument("--no-lcd", action="store_true", help="wireless: leave the HydroShift LCD (and pump speed) alone")
    v.add_argument("--registry", choices=registry.SOURCES, default="lconnect",
                   help="wireless: where the device bindings come from: lconnect (L-Connect's live file, default) "
                        "or snapshot (`illuminate inventory import`); Refresh re-reads the same one")
    v.add_argument("--screens", action="store_true",
                   help="also drive the screens (devices.toml [[screen]] and configured cooler) from the site; "
                        "they send only when the lights do, and the cooler also needs [h2s] serial in "
                        "state/screens.toml and no --no-lcd")
    v.add_argument("--image", help="with --screens: the picture Photo shows on every screen (default: each screen's pick in the "
                        "site, else image in state/screens.toml)")
    v.add_argument("--phone", action="store_true",
                   help="with --screens: also run the phone page on this PC's Tailscale address, for the Home "
                        "Assistant card's Edit / crop button")
    v.add_argument("--react", choices=reactivity.MODES,
                   help="what the lights react to: off, music (the selected output device) or voice "
                        "(Podoodle and Liann); default: off")
    v.add_argument("--fps", type=float, default=30.0, help="frame rate (default 30)")
    v.add_argument("--host", default="127.0.0.1",
                   help="bind address; 0.0.0.0 exposes the site and API to the LAN, with no "
                        "authentication (default 127.0.0.1, this PC only)")
    v.add_argument("--port", type=int, default=8877, help="site port (default 8877)")
    v.add_argument("--duration", type=float, help="stop after this many seconds")
    v.add_argument("--open", action="store_true", help="open the site in the default browser")
    v.add_argument("--stop-file", type=Path, help=argparse.SUPPRESS)
    v.add_argument("--cooling-replay", metavar="TRACE",
                   help="show the cooling policy replaying a JSON trace file, or 'demo' for a built-in"
                        " one; display only - it never sends anything to fans or pump")
    v.add_argument("--cooling", choices=("disabled", "fixed-full"), default="disabled",
                   help="hold every fan and the pump at full speed. Only with --dry-run for now: a real run is "
                        "refused until a supervised capture is approved (docs/cooling.md)")
    v.add_argument("--fan-reference", type=Path, metavar="CAPTURES",
                   help="with --cooling: the file of L-Connect's captured fan commands")
    v.add_argument("--cooling-heartbeat", type=Path, metavar="FILE",
                   help="with --cooling: the file that moves once a second while cooling commands are being sent "
                        "successfully; it does not prove the fans obeyed")
    v.set_defaults(fn=cmd_serve)
    sub.add_parser(
        "doctor",
        help="read-only health check: L-Connect registry, snapshot, DLLs, who owns the devices",
    ).set_defaults(fn=cmd_doctor)
    inv = sub.add_parser("inventory", help="our snapshot of L-Connect's device registry")
    inv_sub = inv.add_subparsers(dest="inventory_cmd", required=True)
    imp = inv_sub.add_parser("import", help="read L-Connect's saved registry (no device is opened) and write the snapshot")
    imp.add_argument("--from", dest="source", help="L-Connect data folder (default: its ProgramData folder)")
    imp.add_argument("--to", help="snapshot file (default: state/inventory.json)")
    imp.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    imp.set_defaults(fn=cmd_inventory_import)
    scr = sub.add_parser("screens", help="the USB screens (TL fans; list and phone add the CPU cooler): list, photo, identify, live stats")
    scr_sub = scr.add_subparsers(dest="screens_cmd", required=True)
    scr_sub.add_parser("list", help="attached screens and their devices.toml labels (writes nothing)").set_defaults(
        fn=cmd_screens_list)
    phone = scr_sub.add_parser(
        "phone",
        help="phone upload/preview/pick page (binds this PC's Tailscale IP only, per-launch secret; USB screens only)",
    )
    phone.add_argument("--port", type=int, default=8878, help="phone page port (default 8878)")
    phone.add_argument("--send", action="store_true", help="really write to the named screen")
    phone.set_defaults(fn=cmd_screens_phone)
    ha = scr_sub.add_parser("home-assistant", help="make the key that lets Home Assistant use the screens (docs/home-assistant.md)")
    ha.add_argument("--new", action="store_true", help="replace the key; the old one stops working at the next start")
    ha.set_defaults(fn=cmd_screens_home_assistant)
    for mode, helptext in (("photo", "show a picture, cropped square and never stretched"),
                           ("identify", "show each screen's number, label and serial"),
                           ("stats", "show live CPU/GPU temperature and load, once a second")):
        sp = scr_sub.add_parser(mode, help=helptext + " (dry run unless --send)")
        sp.add_argument("--serial", help="only this screen (required with --send)")
        sp.add_argument("--send", action="store_true", help="really write to the screen")
        if mode == "photo":
            sp.add_argument("--image", help="the picture to show, at the default fit (default: the screen's pick "
                                            "in the control site, else image in state/screens.toml)")
        if mode == "stats":
            sp.add_argument("--duration", type=float, default=10.0, help="seconds to keep updating (default 10)")
        sp.set_defaults(fn=cmd_screens_show, mode=mode)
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
