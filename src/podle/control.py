"""Live control behind `illuminate serve`: switch profiles, hold single fans, and set master brightness/speed while running.

Changes are prepared on the caller's thread (load the profile, start any new signals), then installed on
the engine thread between ticks via `Engine.call_soon`, so render never sees a half-swapped state.
Profile and mode requests queued behind the switch lock are newest-wins, each among its own kind: a stale one is
skipped before preparation.

Two layers apply on top of any profile, in this order:
- fan holds paint one fan, or any chosen handful, a flat colour, overwriting what the theme drew there;
- masters then scale the whole frame: brightness (and per-group brightness) in place, using
  preallocated uint16 scratch buffers, and speed, which scales the clock the theme sees in the live
  render. Wireless loops can't change their clock, so there speed scales the theme's `LOOP_SPEEDS`
  params instead (see `podle.loop`).

Masters last means a held fan still dims with the master brightness and still goes out with the power
switch, so no hold can leave one fan lit when everything else is off.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from types import ModuleType
from pathlib import Path
from typing import Callable

import numpy as np

from podle import reactivity
from podle.config import (
    Device,
    Profile,
    device_id,
    fan_id,
    hex_to_rgb,
    catalog_profile_path,
    list_profiles,
    load_profile,
    rgb_to_hex,
    save_profile_palette,
)
from podle.cooling.replay import disabled_state
from podle.engine import Engine
from podle.outputs.wireless import WirelessPartialUploadError
from podle.screens import Refused
from podle.signals import make_signal as _make_signal
from podle.signals.base import Signal
from podle.themes import build_params, load_theme

GROUPS = ("fans", "strimer", "pump")  # device kinds in devices.toml
SPEED_RANGE = (0.25, 4.0)
APPLY_TIMEOUT_S = 5.0


class Masters:
    """Master brightness/speed and the light switches, applied to frames in place (no allocation).

    One device's LEDs are scaled by every layer above it: power, master brightness, its group
    (the device kind: fans, strimer, pump) and the device itself. A group and a device each have
    an on switch and a brightness of their own, so switching one off and on again brings back the
    brightness it had - which is what a Home Assistant light entity expects.

    The engine thread changes these while request threads read them in `as_dict`, so every change
    replaces the dict it touches instead of editing one a reader may hold.
    """

    def __init__(self, devices: list[Device]):
        self.on = True
        self.brightness = 1.0
        self.speed = 1.0
        self.groups = {g: 1.0 for g in GROUPS}
        self.groups_on = {g: True for g in GROUPS}
        self._kind = {d.name: d.kind for d in devices}
        self._id = {device_id(d): d.name for d in devices}
        self.devices = {d.name: 1.0 for d in devices}
        self.devices_on = {d.name: True for d in devices}
        self._scratch = {d.name: np.zeros((d.led_count, 3), np.uint16) for d in devices}
        self._k: dict[str, int] = {}
        self._update()

    def copy(self) -> "Masters":
        """Fresh masters with these settings, for a loop render being prepared off the engine thread."""
        clone = Masters.__new__(Masters)
        clone.on, clone.brightness, clone.speed = self.on, self.brightness, self.speed
        clone.groups, clone.groups_on = dict(self.groups), dict(self.groups_on)
        clone.devices, clone.devices_on = dict(self.devices), dict(self.devices_on)
        clone._kind, clone._id = self._kind, self._id
        clone._scratch = {name: np.zeros_like(s) for name, s in self._scratch.items()}
        clone._k = {}
        clone._update()
        return clone

    @staticmethod
    def check(brightness=None, speed=None, groups=None) -> None:
        """Raise ValueError for input `set` would reject (lets callers validate off the engine thread)."""
        for v in (brightness, speed, *(groups or {}).values()):
            if v is not None and float(v) != float(v):
                raise ValueError("not a number")
        for g in groups or {}:
            if g not in GROUPS:
                raise ValueError(f"unknown group {g!r}; known: {', '.join(GROUPS)}")

    def set(self, brightness: float | None = None, speed: float | None = None, groups: dict | None = None) -> None:
        self.check(brightness, speed, groups)
        if brightness is not None:
            self.brightness = _clamp(float(brightness), 0.0, 1.0)
        if speed is not None:
            self.speed = _clamp(float(speed), *SPEED_RANGE)
        if groups:
            self.groups = {**self.groups, **{g: _clamp(float(v), 0.0, 1.0) for g, v in groups.items()}}
        self._update()

    def set_power(self, on: bool) -> None:
        """Black out (False) or restore (True) without touching the stored brightness."""
        self.on = bool(on)
        self._update()

    def check_light(self, group=None, device=None, on=None, brightness=None) -> None:
        """Raise ValueError for input `set_light` would reject (lets callers validate off the engine thread)."""
        if (group is None) == (device is None):
            raise ValueError("name exactly one light: a group or a device")
        if group is not None and group not in GROUPS:
            raise ValueError(f"unknown group {group!r}; known: {', '.join(GROUPS)}")
        if device is not None and device not in self._id:
            raise ValueError(f"unknown device {device!r}; known: {', '.join(self._id)}")
        if on is None and brightness is None:
            raise ValueError("say what to change: on, brightness, or both")
        if on is not None and not isinstance(on, bool):
            raise ValueError("on must be true or false")
        if brightness is not None:
            if isinstance(brightness, bool) or not isinstance(brightness, (int, float)):
                raise ValueError("brightness must be a number from 0 to 1")
            if brightness != brightness:
                raise ValueError("brightness is not a number")

    def set_light(self, group=None, device=None, on: bool | None = None, brightness: float | None = None) -> None:
        """Switch one group or one device on or off, and/or set its own brightness (0..1)."""
        self.check_light(group, device, on, brightness)
        if group is not None:
            if on is not None:
                self.groups_on = {**self.groups_on, group: on}
            if brightness is not None:
                self.groups = {**self.groups, group: _clamp(float(brightness), 0.0, 1.0)}
        else:
            name = self._id[device]
            if on is not None:
                self.devices_on = {**self.devices_on, name: on}
            if brightness is not None:
                self.devices = {**self.devices, name: _clamp(float(brightness), 0.0, 1.0)}
        self._update()

    def _update(self) -> None:
        # Fixed-point factor per device: 256 = unchanged, 0 = off.
        groups, groups_on = self.groups, self.groups_on
        devices, devices_on = self.devices, self.devices_on
        self._k = {
            name: int(round(self.brightness * groups.get(kind, 1.0) * devices[name] * 256))
            if self.on and groups_on.get(kind, True) and devices_on[name] else 0
            for name, kind in self._kind.items()
        }

    def apply(self, frames: dict[str, np.ndarray]) -> None:
        k_by_name, scratch = self._k, self._scratch
        for name, frame in frames.items():
            k = k_by_name[name]
            if k >= 256:
                continue
            if k == 0:
                frame.fill(0)
                continue
            s = scratch[name]
            np.copyto(s, frame)
            np.multiply(s, k, out=s)
            np.right_shift(s, 8, out=s)
            np.copyto(frame, s, casting="unsafe")

    def as_dict(self) -> dict:
        return {"brightness": self.brightness, "speed": self.speed, "groups": dict(self.groups)}

    def lights(self, unavailable: dict[str, str] | None = None) -> dict:
        """Every light switch: the groups, and each device by id, with why a device is not driven."""
        unavailable = unavailable or {}
        groups, groups_on = self.groups, self.groups_on
        devices, devices_on = self.devices, self.devices_on
        return {
            "groups": {
                g: {
                    "on": groups_on[g],
                    "brightness": groups[g],
                    "devices": [i for i, name in self._id.items() if self._kind[name] == g],
                }
                for g in GROUPS
            },
            "devices": {
                i: {
                    "name": name,
                    "group": self._kind[name],
                    "on": devices_on[name],
                    "brightness": devices[name],
                    "unavailable": unavailable.get(name),
                }
                for i, name in self._id.items()
            },
        }


def _clamp(x: float, lo: float, hi: float) -> float:
    return min(max(x, lo), hi)


class FanHolds:
    """Per-fan colour holds, painted over the rendered frame in place (no allocation).

    A hold is one fan's LEDs set to one colour at one brightness, which is what "make that fan
    pink" means on hardware that only ever plays a loop. Everything not held keeps rendering the
    profile, so holding a fan never stops the rest of the case.
    """

    def __init__(self, devices: list[Device]):
        self.fans: dict[str, tuple[str, slice]] = {}
        self.labels: dict[str, str] = {}
        for d in devices:
            for i, label in enumerate(d.fan_labels()):
                self.fans[fan_id(label)] = (d.name, d.fan_slice(i))
                self.labels[fan_id(label)] = label
        self.held: dict[str, dict] = {}
        self._painting: list[tuple[str, slice, np.ndarray]] = []

    def check(self, ids, color=None, brightness=None) -> None:
        """Raise ValueError for input `set` would reject (lets callers validate off the engine thread)."""
        for fan in self.ids(ids):
            if fan not in self.fans:
                raise ValueError(f"unknown fan {fan!r}; known: {', '.join(sorted(self.fans))}")
        if color is not None:
            hex_to_rgb(color)
        if brightness is not None and float(brightness) != float(brightness):
            raise ValueError("brightness is not a number")

    @staticmethod
    def ids(ids) -> list[str]:
        if isinstance(ids, str) or not isinstance(ids, (list, tuple)):
            raise ValueError("fans must be a list of fan ids")
        return [str(i) for i in ids]

    def set(self, ids, color: str | None = None, brightness: float | None = None) -> None:
        """Hold these fans. A colour or brightness left out keeps what that fan already holds.

        The engine thread writes this while a request thread reads it in `as_dict`, so every change
        replaces the dict (and the one hold it touches) instead of editing what a reader may hold.
        """
        self.check(ids, color, brightness)
        holds = dict(self.held)
        for fan in self.ids(ids):
            held = dict(holds.get(fan, {"color": "#FFFFFF", "brightness": 1.0}))
            if color is not None:
                held["color"] = rgb_to_hex(hex_to_rgb(color))
            if brightness is not None:
                held["brightness"] = _clamp(float(brightness), 0.0, 1.0)
            holds[fan] = held
        self.held = holds
        self._update()

    def groups(self, ids) -> set[str]:
        """The device each of these fans belongs to."""
        return {self.fans[fan][0] for fan in ids}

    def release(self, ids=None) -> None:
        """Give these fans (or every fan) back to the profile."""
        dropped = set(self.fans) if ids is None else set(self.ids(ids))
        self.held = {fan: held for fan, held in self.held.items() if fan not in dropped}
        self._update()

    def _update(self) -> None:
        self._painting = [
            (
                *self.fans[fan],
                (hex_to_rgb(held["color"]) * held["brightness"]).astype(np.uint8),
            )
            for fan, held in self.held.items()
        ]

    def apply(self, frames: dict[str, np.ndarray]) -> None:
        # The preview frame set has every device, but a wireless loop frame set can lack one the
        # profile and holds do not drive; there is nothing to paint on it there.
        for name, leds, rgb in self._painting:
            frame = frames.get(name)
            if frame is not None:
                frame[leds] = rgb

    def copy(self) -> "FanHolds":
        """A snapshot that keeps painting what is held now, for a loop render being prepared."""
        clone = FanHolds.__new__(FanHolds)
        clone.fans, clone.labels = self.fans, self.labels
        clone.held = {fan: dict(held) for fan, held in self.held.items()}
        clone._painting = list(self._painting)
        return clone

    def as_dict(self) -> dict:
        return {fan: dict(held) for fan, held in self.held.items()}


@dataclass
class _Prepared:
    profile: Profile
    react: reactivity.Reactivity
    theme: ModuleType
    params: dict
    render: Callable
    loop_render: Callable
    wireless: object | None = None
    started: dict[str, Signal] = field(default_factory=dict)
    seeds: dict[str, dict] = field(default_factory=dict)


class Controller:
    """Owns the engine's render function and signals; swaps profiles live."""

    def __init__(
        self,
        devices: list[Device],
        fps: float = 30.0,
        make_signal: Callable[[str], Signal] = _make_signal,
        lcd: bool = True,
    ):
        self.devices = devices
        self.masters = Masters(devices)
        self.holds = FanHolds(devices)
        self.engine = Engine(devices, self.render, {}, (), (), fps=fps)
        self.wireless = None
        self.screens = None  # podle.outputs.tl_lcd.ScreenManager: the screens, apart from the engine
        self._wireless_targets: list[str] | None = None
        # What the site's Cooling panel shows: a ``podle.cooling.replay.ReplayView`` or, on a dry run,
        # the ``podle.cooling.loop.CoolingLoop``. No request can change cooling; Refresh only has the
        # loop re-check its fan map.
        self.cooling = None
        self.lcd = lcd
        self.profile: Profile | None = None
        self.theme: ModuleType | None = None
        self.params: dict = {}
        self.react: reactivity.Reactivity | None = None  # what the lights react to now
        self._react_choice: str | None = None  # picked by hand; None lets each profile start in its own mode
        self.save_profile: Callable[[str], None] | None = None
        self._make_signal = make_signal
        self._signals: dict[str, Signal] = {}
        self._signal_keys: dict[str, tuple[str, ...]] = {}
        self._render: Callable = _blank
        self._loop_render: Callable = _blank
        self._lock = threading.Lock()  # one change at a time
        self._gen_lock = threading.Lock()
        self._requests = {"profile": 0, "react": 0}  # the newest of each kind; an older one of that kind is skipped
        self._running = False
        self._vt = 0.0
        self._last_t: float | None = None

    # -- hot path (engine thread) -----------------------------------------------------
    def render(self, t: float, values: dict, params: dict, frames: dict) -> None:
        last = self._last_t
        if last is not None:
            self._vt += (t - last) * self.masters.speed
        self._last_t = t
        self._render(self._vt, values, params, frames)
        self.holds.apply(frames)
        self.masters.apply(frames)

    def loop_render(self, t: float, values: dict, params: dict, frames: dict) -> None:
        """Render used by the wireless output's loop buffer: no clock scaling, holds and masters applied."""
        self._loop_render(t, values, params, frames)
        self.holds.apply(frames)
        self.masters.apply(frames)

    # -- control (any thread) -----------------------------------------------------------
    def attach_wireless(self, wireless, targets: list[str] | None = None) -> None:
        self.wireless = wireless
        self._wireless_targets = targets
        wireless.bind_signals(self.engine.signal_values)
        self.engine.outputs.append(wireless)

    def wireless_params(self) -> dict:
        """The active params with the theme's loop speeds scaled by the master speed."""
        return self._scaled_wireless_params(self.theme, self.params)

    def _scaled_wireless_params(self, theme, params: dict) -> dict:
        out = dict(params)
        for key in getattr(theme, "LOOP_SPEEDS", ()):
            if key in out:
                out[key] = out[key] * self.masters.speed
        return out

    def prepare_launch(self, slug: str, react: str = "off") -> None:
        """Choose reactivity before preparing or starting any signals."""
        reactivity.check(react)
        self._react_choice = react
        self._switch("profile", lambda: self._prepare(catalog_profile_path(slug), react))

    def switch(self, slug: str) -> None:
        """Switch profile. A mode picked by hand stays."""
        def prepare():
            if self.save_profile is not None:
                if slug not in list_profiles():
                    raise ValueError("choose an installed profile from the catalog")
                return self._prepare(catalog_profile_path(slug), self._react_choice)
            return self._prepare(slug, self._react_choice)

        def saved():
            if self.save_profile is not None:
                self.save_profile(self.profile.slug)

        self._switch("profile", prepare, saved)

    def set_react(self, mode: str) -> None:
        """Off, music or voice, on this profile and the ones picked after it. Colours being tried out stay."""
        reactivity.check(mode)

        def prepare():
            if self.profile is None:
                raise ValueError("no profile is active")
            source = catalog_profile_path(self.profile.slug) if self.save_profile is not None else self.profile.slug
            return self._prepare(source, mode, {k: self.params["palette"][k] for k in self.profile.palette})

        def chosen():
            self._react_choice = mode

        self._switch("react", prepare, chosen)

    def _switch(self, kind: str, prepare: Callable[[], _Prepared], done: Callable[[], None] = lambda: None) -> None:
        with self._gen_lock:
            self._requests[kind] += 1
            gen = self._requests[kind]
        with self._lock:
            if gen != self._requests[kind]:
                return  # a newer one is waiting; let it win instead of flashing through this one
            prep = prepare()
            wireless = self.wireless if prep.wireless is not None else None
            wireless_was_suspended = wireless.suspended if wireless is not None else False
            installed = False
            was_running = self._running

            def install():
                nonlocal installed
                stale = self._install(prep)
                installed = True
                return stale

            try:
                for name, signal in prep.started.items():
                    prep.seeds[name] = signal.read()
                if gen != self._requests[kind]:
                    for s in prep.started.values():
                        s.stop()
                    return
                if wireless is not None:
                    wireless.pause_for_retarget()
                    wireless.wait_for_retarget_upload(prep.wireless)

                    def render():
                        values = dict(self.engine.signal_values)
                        wanted = set(prep.react.signals)
                        for name, keys in self._signal_keys.items():
                            if name not in wanted:
                                for key in keys:
                                    values[key] = 0.0
                        for seed in prep.seeds.values():
                            values.update(seed)
                        return wireless.render_retarget(prep.wireless, values)

                    rendered = self._apply(render, timeout=None, require_running=was_running)
                    wireless.upload_retarget(prep.wireless, rendered)
                stale = self._apply(
                    install,
                    timeout=None if wireless is not None else APPLY_TIMEOUT_S,
                    require_running=was_running,
                )
            except BaseException as error:
                if (
                    wireless is not None
                    and not wireless_was_suspended
                    and not isinstance(error, WirelessPartialUploadError)
                ):
                    wireless.resume()
                if not installed:
                    for s in prep.started.values():
                        s.stop()
                raise
            try:
                if gen == self._requests[kind]:
                    done()
            finally:
                for s in stale:
                    s.stop()

    def refresh_devices(self) -> dict:
        """Re-read the run's registry source: drive whatever is bound now, and say what changed.

        Devices are bound and fans are swapped in L-Connect, not here, so this is the way that
        reaches a running server. It reconciles availability and identity only: `devices.toml` keeps
        the names and positions, and nothing here writes to it.
        """
        with self._lock:
            w = self.wireless
            if w is None:
                raise ValueError("no wireless output is attached, so there is no registry to re-read")
            recheck = getattr(self.cooling, "refresh_inventory", None)
            try:
                plan, report = w.prepare_refresh()
            finally:
                if recheck is not None:
                    recheck()
            was_suspended = w.suspended
            # The devices that just came back are playing whatever L-Connect last gave them, so the
            # whole target set is re-uploaded, exactly as a profile switch does it.
            try:
                w.pause_for_retarget()
                w.wait_for_retarget_upload(plan)
                rendered = self._apply(
                    lambda: w.render_retarget(plan, self.engine.signal_values),
                    timeout=None,
                    require_running=self._running,
                )
                w.upload_retarget(plan, rendered)
                self._apply(lambda: w.apply_retarget(plan), timeout=None, require_running=self._running)
            except BaseException as error:
                if not was_suspended and not isinstance(error, WirelessPartialUploadError):
                    w.resume()
                raise
            return report

    def set_masters(self, **kw) -> None:
        with self._lock:
            Masters.check(**kw)

            def change():
                self.masters.set(**kw)
                self._retarget_wireless()

            self._apply(change)

    def set_power(self, on: bool) -> None:
        with self._lock:

            def change():
                self.masters.set_power(on)
                self._retarget_wireless()

            self._apply(change)

    def set_light(self, group=None, device=None, on: bool | None = None, brightness: float | None = None) -> None:
        """Switch one group (fans, strimer, pump) or one device on or off, and/or set its brightness."""
        with self._lock:
            self.masters.check_light(group, device, on, brightness)

            def change():
                self.masters.set_light(group, device, on, brightness)
                self._retarget_wireless()

            self._apply(change)

    def hold_fans(self, ids, color: str | None = None, brightness: float | None = None) -> None:
        """Paint these fans one colour until they are released."""
        with self._lock:
            self.holds.check(ids, color, brightness)
            plan = self._loop_plan({*self.holds.held, *self.holds.ids(ids)})

            def change():
                self.holds.set(ids, color, brightness)

            if plan is None:

                def change_in_place():
                    change()
                    self._retarget_wireless()

                self._apply(change_in_place)
            else:
                self._swap_loop_targets(plan, change)

    def release_fans(self, ids=None) -> None:
        """Give these fans (or every held fan) back to the running profile."""
        with self._lock:
            if ids is not None:
                self.holds.check(ids)
            freed = set(self.holds.held) if ids is None else set(self.holds.held) & set(self.holds.ids(ids))
            plan = self._loop_plan(set(self.holds.held) - freed, release=frozenset(self.holds.groups(freed)))

            def change():
                self.holds.release(ids)
                self._retarget_wireless()

            if plan is None:
                self._apply(change)
                return
            w = self.wireless
            upload = w.prepare_retarget(
                self.theme,
                self.loop_render,
                self.wireless_params(),
                targets=w.targets,
                lcd=self.profile.lcd if self.lcd else None,
            )
            was_suspended = w.suspended
            w.pause_for_retarget()
            try:
                self._apply(change)
                w.wait_for_retarget_upload(upload)
                rendered = self._apply(
                    lambda: w.render_retarget(upload, self.engine.signal_values),
                    timeout=None,
                    require_running=self._running,
                )
                w.upload_retarget(upload, rendered)
                self._apply(lambda: w.apply_retarget(plan), timeout=None, require_running=self._running)
            except BaseException as error:
                if not was_suspended and not isinstance(error, WirelessPartialUploadError):
                    w.resume()
                raise

    def set_palette(self, slug: str, colors: dict) -> None:
        """Preview a colour change on the running profile's palette. Applies live, writes nothing.

        Only colours already named in the profile's `[palette]` may be changed.
        A request for a profile that's no longer active is ignored: a newer switch already won.
        """
        if not isinstance(colors, dict) or not colors:
            raise ValueError("colors must be a non-empty object of colour name to #RRGGBB")
        with self._lock:
            if self.profile is None:
                raise ValueError("no profile is active")
            if self.profile.slug != slug:
                return
            known = self.profile.palette
            parsed = {}
            for key, value in colors.items():
                if key not in known:
                    raise ValueError(f"unknown palette colour {key!r}; known: {', '.join(sorted(known))}")
                parsed[key] = hex_to_rgb(value)

            def change():
                pal = self.params["palette"]
                for key, rgb in parsed.items():
                    pal[key][:] = rgb
                self._retarget_wireless()

            self._apply(change)

    def save_palette(self, slug: str) -> None:
        """Write the live palette to `profiles/<slug>.toml`; refuses unless that's the active profile."""
        with self._lock:
            if self.profile is None or self.profile.slug != slug:
                active = self.profile.slug if self.profile else "none"
                raise ValueError(f"cannot save {slug!r}: {active} is the active profile")
            colors = {key: rgb_to_hex(self.params["palette"][key]) for key in self.profile.palette}
            save_profile_palette(slug, colors)

    def set_screens(self, mode: str, serials: list[str] | None = None) -> None:
        if self.screens is None:
            raise Refused("the screens are off; start `illuminate serve` with --screens")
        self.screens.set_mode(mode, serials)

    def screens_with_library(self):
        """The screen manager, when it keeps a picture library (`illuminate serve --screens`)."""
        if self.screens is None:
            raise Refused("the screens are off; start `illuminate serve` with --screens")
        if getattr(self.screens, "library", None) is None:
            raise Refused("this run keeps no picture library")
        return self.screens

    def pick_screen(self, serials: list[str] | None, image: str | None, placement) -> None:
        """Choose what one screen shows in Photo (a library picture, where it sits) and save it.

        A pick always names exactly one screen, sending or not; a screen already in Photo gets the new frame.
        """
        screens = self.screens_with_library()
        if not serials or len(serials) != 1:
            raise ValueError("picking a picture names exactly one screen (serials: [one serial])")
        screens.set_pick(serials[0], image, placement, keep_image=image is None)

    def close(self) -> None:
        if self.screens is not None:
            self.screens.close()
        with self._lock:
            for s in self._signals.values():
                s.stop()
            self._signals.clear()

    def run(self, duration: float | None = None, on_ready: Callable[[], None] | None = None) -> None:
        self._running = True
        try:
            self.engine.run(duration=duration, on_ready=on_ready)
        finally:
            self._running = False

    def fan_groups(self) -> list[dict]:
        """Every fan in the case, by position, with why a group can't be driven when it can't.

        `lcd` is what L-Connect's registry says about that fan, not what its label claims, so a fan
        swapped for one with a screen shows up here even though the label still says otherwise.
        """
        unavailable = getattr(self.wireless, "unavailable", {})
        rf = getattr(self.wireless, "_rf_devices", {})
        out = []
        for d in self.devices:
            if d.kind != "fans":
                continue
            lcd = (rf.get(d.mac.lower()).lcd if rf.get(d.mac.lower()) else ()) or ()
            out.append({
                "name": d.name,
                "position": d.position,
                "unavailable": unavailable.get(d.name),
                "fans": [
                    {"id": fan_id(label), "label": label, "lcd": bool(lcd[i]) if i < len(lcd) else None}
                    for i, label in enumerate(d.fan_labels())
                ],
            })
        return out

    def state(self) -> dict:
        p = self.profile
        w = self.wireless
        colors = {}
        if p is not None:
            pal = self.params.get("palette", {})
            colors = {key: rgb_to_hex(pal[key]) for key in p.palette if key in pal}
        return {
            "fans": {"groups": self.fan_groups(), "held": self.holds.as_dict()},
            "profile": p.slug if p else None,
            "name": p.name if p else None,
            "theme": p.theme if p else None,
            "colors": colors,
            "react": self.react_state(),
            "on": self.masters.on,
            "masters": self.masters.as_dict(),
            "lights": self.masters.lights(getattr(w, "unavailable", None)),
            "fps": self.engine.fps,
            "ticks": self.engine.ticks,
            "screens": None if self.screens is None else self.screens.state(),
            "cooling": disabled_state() if self.cooling is None else self.cooling.as_dict(),
            "wireless": None if w is None else {
                "sending": bool(w.send_for_real),
                "devices": [d.name for d in w.devices],
                "unavailable": dict(w.unavailable),
                "uploads": w.stats.uploads,
                "last_upload_ms": round(w.stats.last_upload_ms),
                "last_bpm": w.stats.last_bpm,
                "errors": list(w.stats.errors),
            },
        }

    def react_state(self) -> dict:
        """The mode, what is being listened to and how that goes, and how late the real lights follow."""
        mode = self.react.mode if self.react else "off"
        listening = {name: getattr(self._signals.get(name), "status", None) for name in ("audio", "voice")}
        return {
            "mode": mode,
            "modes": list(reactivity.MODES),
            "delay": reactivity.DELAY[mode],
            **{name: status() if status is not None else None for name, status in listening.items()},
        }

    # -- internals --------------------------------------------------------------------
    def _apply(
        self,
        fn: Callable,
        timeout: float | None = APPLY_TIMEOUT_S,
        require_running: bool = False,
    ):
        """Run fn on the engine thread (or now, if the engine isn't running) and return its result."""
        if not self._running:
            if require_running:
                raise RuntimeError("engine stopped before applying the change")
            return fn()
        done = threading.Event()
        guard = threading.Lock()
        state = ["pending"]
        result = []
        error: list[Exception] = []

        def cancel(message: str) -> None:
            with guard:
                if state[0] == "pending":
                    state[0] = "cancelled"
                    raise RuntimeError(message)

        def call():
            with guard:
                if state[0] == "cancelled":
                    done.set()
                    return
                state[0] = "running"
            try:
                result.append(fn())
            except Exception as e:
                error.append(e)
            finally:
                with guard:
                    state[0] = "done"
                done.set()

        self.engine.call_soon(call)
        deadline = None if timeout is None else time.perf_counter() + timeout
        while not done.wait(0.05):
            if require_running and not self._running:
                cancel("engine stopped before applying the change")
            if deadline is not None and time.perf_counter() >= deadline:
                cancel(f"engine didn't apply the change within {timeout:g} s")
        if error:
            raise error[0]
        if not result:
            raise RuntimeError("engine stopped while applying the change")
        return result[0]

    def _prepare(self, slug: str | Path, mode: str | None = None, palette: dict | None = None) -> _Prepared:
        p = load_profile(slug)
        theme = load_theme(p.theme)
        params = build_params(theme, self.devices, {**p.palette, **(palette or {})}, p.params)
        react = reactivity.plan(p, theme, mode)
        render = react.render(self.devices)
        loop_render = react.render(self.devices, loop=True)
        wireless = None
        if self.wireless is not None:
            cfg = react.wireless
            targets = self._loop_targets(self._base_targets(cfg), self.holds.held)

            loop_masters = self.masters.copy()
            loop_holds = self.holds.copy()

            def wireless_render(t, values, loop_params, frames):
                loop_render(t, values, loop_params, frames)
                loop_holds.apply(frames)
                loop_masters.apply(frames)

            wireless = self.wireless.prepare_retarget(
                theme,
                wireless_render,
                self._scaled_wireless_params(theme, params),
                targets=targets,
                lcd=p.lcd if self.lcd else None,
                refresh_s=float(cfg.get("refresh_s", 4.0)),
                beats=int(cfg.get("beats", 8)),
                frames_per_beat=int(cfg.get("frames_per_beat", 6)),
                watch=react.watch,
            )
        prep = _Prepared(p, react, theme, params, render, loop_render, wireless)
        try:
            for name in react.signals:
                if name not in self._signals:
                    s = self._make_signal(name)
                    s.start()
                    prep.started[name] = s
        except Exception:
            for s in prep.started.values():
                s.stop()
            raise
        return prep

    def _install(self, prep: _Prepared) -> list[Signal]:
        """Engine thread. Returns signals no longer needed, for the caller to stop off-thread."""
        values = self.engine.signal_values
        for name, s in prep.started.items():
            self._signals[name] = s
            seed = prep.seeds[name]
            self._signal_keys[name] = tuple(seed)
            values.update(seed)
        wanted = prep.react.signals
        stale = []
        for name in [n for n in self._signals if n not in wanted]:
            for key in self._signal_keys.pop(name, ()):
                values[key] = 0.0  # don't let e.g. an old bpm drive the next profile
            stale.append(self._signals.pop(name))
        self.engine.signals = [self._signals[n] for n in wanted]
        self.engine.params = prep.params
        self.profile, self.theme, self.params = prep.profile, prep.theme, prep.params
        self.react = prep.react
        self._render, self._loop_render = prep.render, prep.loop_render
        if prep.wireless is not None:
            self.wireless.apply_retarget(prep.wireless)
        return stale

    def _base_targets(self, cfg: dict) -> list[str] | None:
        return self._wireless_targets if self._wireless_targets is not None else cfg.get("targets")

    def _loop_targets(self, base: list[str] | None, held) -> list[str] | None:
        """The profile's own targets plus the groups of held fans those targets do not already reach."""
        if base is None:
            return None
        wanted = set(base)
        covered = {d.name for d in self.devices if not wanted or d.selectors() & wanted}
        return [*base, *sorted(self.holds.groups(held) - covered)]

    def _loop_plan(self, held, release: frozenset[str] = frozenset()):
        """The wireless retarget a change of holds needs, or None when the loop already covers it."""
        w = self.wireless
        if w is None or self.profile is None:
            return None
        targets = self._loop_targets(self._base_targets(self.profile.wireless), held)
        if targets is None or (w.targets is not None and set(targets) == set(w.targets)):
            return None
        return w.prepare_retarget(
            self.theme,
            self.loop_render,
            self.wireless_params(),
            targets=targets,
            lcd=self.profile.lcd if self.lcd else None,
            release=release,
        )

    def _swap_loop_targets(self, plan, change: Callable) -> None:
        """Run `change` and install `plan` together on the engine thread."""
        w = self.wireless
        was_suspended = w.suspended
        w.pause_for_retarget()
        try:

            def swap():
                change()
                w.apply_retarget(plan)

            self._apply(swap)
        except BaseException:
            if not was_suspended:
                w.resume()
            raise

    def _retarget_wireless(self) -> None:
        w = self.wireless
        if w is not None and self.profile is not None:
            w.update_render(self.theme, self.loop_render, self.wireless_params(), lcd=self.profile.lcd if self.lcd else None)


def _blank(t, values, params, frames) -> None:
    for f in frames.values():
        f.fill(0)
