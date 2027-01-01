"""Wireless output: tempo-synced loops for the Lian Li wireless devices, plus the HydroShift LCD.

The devices can't take per-frame updates; they loop an uploaded animation. So instead of sending
every engine frame, this output:

1. checks once per tick whether an upload is due: the tempo changed, a watched signal (loudness, a
   voice agent speaking) moved by `STEP` since the last upload, or `refresh_s` elapsed with a beat to
   stay aligned to. Never sooner than `MIN_GAP_S` after the previous one, nor with the dongle busy
   more than half the time. After rendering settings change it waits `settle_s` first, so a burst of
   quick changes uploads only the last one;
2. if so, renders `beats` beats of animation at the detected BPM (theme + reactions, with the beat and
   speech shapes of `podle.reactivity` at the loudness heard now) into a preallocated loop buffer, on
   the engine thread. It goes on from where the playing loop is, allowing for how long each device's
   upload takes, so a new loop does not jump and beats land on time;
3. hands the loop to a background worker, which compresses every device's loop before it uploads
   any of them, so a loop that is too big refuses the whole switch instead of half-applying it.

Confirmed profile switches settle on the caller thread, render on the engine thread, then compress and upload on the caller thread before the controller commits the profile.
LCD blocks, which carry the pump speed, go out between two devices of a loop and never wait for all of it.
With `lcd` settings it also sends the HydroShift LCD block every `lcd_interval` seconds. Without any, but with
`readings` (`podle.screens.sensors.Sensors.read`), it sends the default screen of `podle.wireless.cooler`.
That block also sets the pump speed, so it is only ever built by the pump's `AioComposer`, at the
moment it is written: see `podle.wireless.aio` for its single-owner and conflict rules.
While cooling manages the pump, only `write_cooling` sends that block: startup, profile switches, refreshes and the
periodic update send none, and the screen intent goes out inside cooling's next one.
The protocol has no readback or atomic multi-device commit, so a transport failure can leave devices mismatched until a profile is re-applied.
Dry-run unless `send=True`; see `podle.wireless.transport` for the safety guards.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Callable

import numpy as np

from podle.config import Device
from podle.loop import LoopBuffer, fit_to_loop
from podle.reactivity import beat_shape, speech_shape
from podle.wireless import registry
from podle.wireless.aio import DEFAULT_PUMP_CODE, AioComposer, AioRoute, AioSettings, PumpConflict
from podle.wireless.cooler import READINGS as LCD_SLOTS, default_display, with_readings
from podle.wireless.dongle_lock import DongleLock
from podle.wireless.effect import Effect, fit_loop
from podle.wireless.packets import EffectHeader, new_effect_index, parse_mac, upload_plan
from podle.wireless.transport import DryRunTransport, UsbTransport, execute

# A full pass over the six devices was measured at 796 ms, so live sound cannot be streamed to them.
MIN_GAP_S = 2.0  # between two automatic loop uploads
STEP = 0.18  # how far a watched signal (0..1) must move before a new loop is worth it
SMOOTH_S = 1.2  # loudness is averaged over about this long first
TEMPO_HOLD_S = 1.0  # a new tempo, or the beat going away, must last this long
SAME_BPM = 1.5  # tempo estimates this close are the same song
SOUND_KEYS = ("level", "bass", "mid", "treble")
MAX_LEAD_S = 3.0  # cap on the measured upload delay a loop is rendered ahead by

ENCODERS = 3  # compressing takes longer than sending; the codec runs outside the GIL
LCD_CHECK_S = 0.1  # how often a waiting LCD block is looked for meanwhile

COOLING = "cooling"  # the pump owner while a run manages cooling


def _lcd_fans(flags: tuple[bool, ...]) -> str:
    """'fans 1, 2' - which fans of a group L-Connect has a screen bound on."""
    fans = [str(i + 1) for i, on in enumerate(flags) if on]
    return "fans " + ", ".join(fans) if fans else "none"


def _refresh_interval(value: float) -> float:
    interval = float(value)
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("wireless refresh_s must be finite and positive")
    return interval


@dataclass
class WirelessStats:
    uploads: int = 0
    lcd_updates: int = 0
    last_upload_ms: float = 0.0  # compressing and sending
    last_send_ms: float = 0.0  # the dongle's part of it
    last_bpm: float = 0.0
    # Colour depth the last loop went out at, per device. Below QUANTIZE_BITS the loop did not fit
    # the device's 12288-byte cap at full depth; see `podle.wireless.effect.fit_loop`.
    colour_bits: dict[str, int] = field(default_factory=dict)
    errors: deque = field(default_factory=lambda: deque(maxlen=20))


class WirelessCoverageError(ValueError):
    pass


class WirelessUploadError(RuntimeError):
    pass


class WirelessPartialUploadError(WirelessUploadError):
    pass


class _Superseded(Exception):
    """A background loop dropped while compressing: a change has suspended uploads and will replace it."""


class _DeviceUploadError(RuntimeError):
    def __init__(self, transmission_started: bool, device: str):
        super().__init__(f"{device} upload failed")
        self.transmission_started = transmission_started


@dataclass
class _Retarget:
    theme: object
    render: Callable
    params: dict
    devices: list[Device]
    rf: dict
    master_mac: str
    channel: int
    buf: LoopBuffer
    pump: Device | None
    lcd: AioSettings | None
    lcd_slots: dict | None
    lcd_cfg: dict | None
    targets: list[str] | None
    rf_devices: dict
    unavailable: dict[str, str]
    refresh_s: float
    beats: int
    frames_per_beat: int
    watch: tuple[str, ...]
    heard: dict = field(default_factory=dict)  # the signals its loop was rendered from
    tempo_key: tuple | None = None
    next_upload: float = 0.0
    next_lcd: float = 0.0
    last_bpm: float = 0.0


@dataclass
class _RenderedRetarget:
    key: tuple
    interval: float
    loops: dict[str, np.ndarray]
    bpm: float
    lcd: tuple[Device, AioSettings | None, dict | None] | None


class WirelessOutput:
    name = "wireless"

    def __init__(
        self,
        devices: list[Device],
        theme,
        render: Callable,
        params: dict,
        *,
        targets: list[str] | None = None,
        send: bool = False,
        refresh_s: float = 4.0,
        settle_s: float = 0.5,
        beats: int = 8,
        frames_per_beat: int = 6,
        min_conf: float = 0.3,
        lcd: dict | None = None,
        lcd_interval: float = 1.0,
        leave_pump: bool = False,
        readings: Callable[[], dict] | None = None,
        watch: tuple[str, ...] = ("level",),
        rf_devices: dict[str, registry.RfDevice] | None = None,
        registry_source: registry.RegistrySource | None = None,
        transport_factory: Callable | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ):
        self._all_devices = list(devices)
        # Startup and every Refresh read this one source, so they can never disagree about where
        # the bindings come from.
        self.registry_source = registry_source or registry.select()
        self._rf_devices = rf_devices if rf_devices is not None else self.registry_source.load()
        self.unavailable = self._unavailable(self._rf_devices)
        self.targets = list(targets) if targets is not None else None
        self.devices, self.rf, self.master_mac, self.channel = self._resolve_targets(
            targets, self._rf_devices, self.unavailable
        )

        self.theme, self.params, self.send_for_real = theme, params, send
        self._looper = SimpleNamespace(render=render)  # theme + reactions, as LoopBuffer expects
        self.refresh_s = _refresh_interval(refresh_s)
        self.settle_s, self.beats, self.min_conf = settle_s, beats, min_conf
        self.frames_per_beat = frames_per_beat
        self.buf = LoopBuffer(self.devices, frames=beats * frames_per_beat, interval=0.1)

        self.pump = next((d for d in self.devices if d.kind == "pump"), None)
        # The single owner of the pump's LCD block, and so of its speed. `leave_pump` is --no-lcd's
        # promise: no block at all, and no managed pump either.
        pump_dev = next((d for d in self._all_devices if d.kind == "pump"), None)
        self.aio = AioComposer(parse_mac(pump_dev.mac), leave_pump=leave_pump) if pump_dev else None
        self._live_readings = None if leave_pump else readings  # non-blocking; turns the default screen on
        self.lcd_cfg = lcd
        self.lcd = self._display(lcd, params, targets, self.pump)
        self.lcd_slots = self._slots(lcd)
        self.lcd_interval = lcd_interval

        self.signals: dict = {}
        self._watch(watch, {})
        self._origin: float | None = None  # when the animation started; loops continue from there
        self._rendered_at = 0.0
        self._lead: dict[str, tuple[int, float]] = {}  # per device: loop frames, seconds from render to playing
        self._last_upload = float("-inf")
        self._failed = False  # a background loop may not have gone out: the lights are behind
        self._new_key: tuple | None = None
        self._new_key_since = 0.0
        self.stats = WirelessStats()
        self._clock = clock
        self._factory = transport_factory or (
            (lambda: UsbTransport.for_master(self.master_mac, self.channel)) if send else DryRunTransport
        )
        self._transport = None
        self._fan_check: Callable[[bytes, int, int], None] | None = None  # set by manage_cooling
        self._next_upload = 0.0
        self._next_lcd = 0.0
        self._settle_until = 0.0
        self._tempo_key: tuple | None = None
        self._jobs: dict = {}  # one slot per kind ("lcd", "loop"): newest wins, and LCD updates never push out a loop
        self._jobs_lock = threading.Lock()
        self._transport_lock = DongleLock()
        self._wake = threading.Event()
        self._busy = threading.Event()
        self._suspended = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- Output interface ----------------------------------------------------------
    def bind_signals(self, values: dict) -> None:
        """The engine's live signal dict."""
        self.signals = values
        self._watch(self.watch, values)

    def _watch(self, keys, values: dict) -> None:
        """Start following these signals, from what they are in `values`."""
        self.watch = tuple(keys)
        self._live = {k: float(values.get(k, 0.0)) for k in dict.fromkeys((*SOUND_KEYS, *self.watch))}
        self._sent = dict(self._live)  # what the loop now playing was rendered from
        self._followed: float | None = None

    @property
    def suspended(self) -> bool:
        return self._suspended.is_set()

    def prepare_retarget(
        self,
        theme,
        render: Callable,
        params: dict,
        *,
        targets: list[str] | None = None,
        lcd: dict | None = None,
        refresh_s: float | None = None,
        beats: int | None = None,
        frames_per_beat: int | None = None,
        watch: tuple[str, ...] | None = None,
        rf_devices: dict | None = None,
        unavailable: dict[str, str] | None = None,
        release: frozenset[str] = frozenset(),
    ) -> _Retarget:
        rf_devices = self._rf_devices if rf_devices is None else rf_devices
        unavailable = self.unavailable if unavailable is None else unavailable
        devices, rf, master_mac, channel = self._resolve_targets(targets, rf_devices, unavailable)
        next_names = {d.name for d in devices}
        # A device that has gone out of L-Connect's registry cannot be left playing anything:
        # it is unreachable either way, so only a device we could still drive counts as dropped.
        removed = sorted(
            d.name
            for d in self.devices
            if d.name not in next_names and d.name not in unavailable and d.name not in release
        )
        if removed:
            raise WirelessCoverageError(
                f"wireless retarget would leave devices on the previous profile: {', '.join(removed)}"
            )
        next_refresh = self.refresh_s if refresh_s is None else _refresh_interval(refresh_s)
        next_beats = self.beats if beats is None else int(beats)
        next_frames = self.frames_per_beat if frames_per_beat is None else int(frames_per_beat)
        if next_beats < 1 or next_frames < 1:
            raise ValueError("wireless beats and frames_per_beat must be positive")
        pump = next((d for d in devices if d.kind == "pump"), None)
        # A managed pump must keep getting its block; one L-Connect no longer has bound can't anyway.
        display = self._display(lcd, params, targets, pump)
        if self.pump_owner is not None and not self._pump_targeted(targets):
            raise PumpConflict(
                f"wireless retarget would stop sending the pump speed {self.pump_owner!r} manages; keep the pump targeted"
            )
        return _Retarget(
            theme=theme,
            render=render,
            params=params,
            devices=devices,
            rf=rf,
            master_mac=master_mac,
            channel=channel,
            buf=LoopBuffer(devices, frames=next_beats * next_frames, interval=0.1),
            pump=pump,
            lcd=display,
            lcd_slots=self._slots(lcd),
            lcd_cfg=lcd,
            targets=list(targets) if targets is not None else None,
            rf_devices=rf_devices,
            unavailable=unavailable,
            refresh_s=next_refresh,
            beats=next_beats,
            frames_per_beat=next_frames,
            watch=self.watch if watch is None else tuple(watch),
        )

    def pause_for_retarget(self) -> None:
        """Discard pending old-profile work and wait for any active upload to finish."""
        was_suspended = self.suspended
        self._suspended.set()
        with self._jobs_lock:
            self._jobs.clear()
        deadline = time.perf_counter() + 5.0
        while self._busy.is_set():
            if time.perf_counter() >= deadline:
                if not was_suspended:
                    self.resume()
                raise RuntimeError("wireless upload didn't finish within 5 s")
            time.sleep(0.001)

    def apply_retarget(self, plan: _Retarget) -> None:
        """Install a fully validated target plan and resume uploads."""
        self.theme, self.params = plan.theme, plan.params
        self._looper.render = plan.render
        self.devices, self.rf = plan.devices, plan.rf
        self.master_mac, self.channel = plan.master_mac, plan.channel
        self.buf, self.pump = plan.buf, plan.pump
        self.lcd, self.lcd_slots, self.lcd_cfg = plan.lcd, plan.lcd_slots, plan.lcd_cfg
        self.targets = plan.targets
        self._rf_devices, self.unavailable = plan.rf_devices, plan.unavailable
        self.refresh_s, self.beats = plan.refresh_s, plan.beats
        self.frames_per_beat = plan.frames_per_beat
        self._tempo_key = plan.tempo_key
        self._watch(plan.watch, plan.heard or self.signals)
        self._failed = False
        self._last_upload = self._clock()
        self._next_upload = plan.next_upload
        self._next_lcd = plan.next_lcd
        self.stats.last_bpm = plan.last_bpm
        self._settle_until = 0.0 if plan.tempo_key is not None else self._clock() + self.settle_s
        self._suspended.clear()

    def resume(self) -> None:
        """Carry on with the installed plan; whatever the pause discarded is uploaded again."""
        self._failed = True
        self._suspended.clear()

    def prepare_refresh(self, rf_devices: dict | None = None) -> tuple[_Retarget, dict]:
        """Re-read the registry source and plan what can be driven now, plus what changed.

        Binding a device in L-Connect, or swapping a fan for one with a screen, happens over there
        while we are running; this is how that reaches us without a restart. Nothing is installed
        until `apply_retarget`, so a registry that can't be resolved leaves the run as it was.
        """
        now = self.registry_source.load() if rf_devices is None else rf_devices
        unavailable = self._unavailable(now)
        plan = self.prepare_retarget(
            self.theme,
            self._looper.render,
            self.params,
            targets=self.targets,
            lcd=self.lcd_cfg,
            rf_devices=now,
            unavailable=unavailable,
        )
        return plan, self._changes(now, unavailable)

    def _changes(self, now: dict, unavailable: dict[str, str]) -> dict:
        """What this registry says that the one we are running on did not."""
        known = {d.mac.lower(): d for d in self._all_devices}
        restored = sorted(name for name in self.unavailable if name not in unavailable)
        lost = {name: why for name, why in unavailable.items() if name not in self.unavailable}
        changed = {}
        for mac, device in known.items():
            before, after = self._rf_devices.get(mac), now.get(mac)
            if before is None or after is None:
                continue
            said = []
            for attr, label in (("fans", "fan count"), ("led_num", "LED count"), ("rx_type", "rx_type")):
                if getattr(before, attr) != getattr(after, attr):
                    said.append(f"{label} {getattr(before, attr)} -> {getattr(after, attr)}")
            if before.lcd != after.lcd:
                said.append(f"LCD screens {_lcd_fans(before.lcd)} -> {_lcd_fans(after.lcd)}")
            if said:
                changed[device.name] = ", ".join(said)
        return {
            "restored": restored,
            "lost": lost,
            "changed": changed,
            # Bound in L-Connect, named nowhere in devices.toml: a swapped group needs a line there.
            "unknown": sorted(mac for mac, r in now.items() if r.bound and mac not in known),
        }

    def retarget(self, theme, render: Callable, params: dict, **kw) -> None:
        """Validate and install a different target set, theme, params, and loop buffer."""
        if "targets" not in kw:
            kw["targets"] = [d.name for d in self.devices]
        plan = self.prepare_retarget(theme, render, params, **kw)
        was_suspended = self.suspended
        self.pause_for_retarget()
        try:
            self.apply_retarget(plan)
        except Exception:
            if not was_suspended:
                self.resume()
            raise

    def upload_current(self) -> None:
        with self._transport_lock:
            if self._transport is None:
                names = ", ".join(d.name for d in self.devices)
                raise WirelessUploadError(f"wireless profile was not applied to devices: {names}")
        if self.settle_s > 0:
            time.sleep(self.settle_s)
        key = self._tempo()
        interval, loops, bpm = self._render_loop_for(
            self.theme, self.params, self.buf, self._looper.render, self.beats, key, self.signals
        )
        lcd = self._lcd_job(self.pump, self.lcd, self.lcd_slots, self.signals)
        with self._transport_lock:
            if self._transport is None:
                names = ", ".join(d.name for d in self.devices)
                raise WirelessUploadError(f"wireless profile was not applied to devices: {names}")
            self._busy.set()
            try:
                self._upload_devices(self.devices, self.rf, interval, loops, lcd=lcd, confirmed_switch=True)
            finally:
                self._busy.clear()
        self._tempo_key = key
        self._watch(self.watch, self.signals)
        self._last_upload = self._clock()
        self._next_upload = self._last_upload + self.refresh_s
        self._next_lcd = self._clock() + self.lcd_interval if lcd is not None else 0.0
        self._settle_until = 0.0
        self.stats.last_bpm = bpm

    def wait_for_retarget_upload(self, plan: _Retarget) -> None:
        with self._transport_lock:
            if self._transport is None:
                names = ", ".join(d.name for d in plan.devices)
                raise WirelessUploadError(f"wireless profile was not applied to devices: {names}")
        if self.settle_s > 0:
            time.sleep(self.settle_s)

    def render_retarget(self, plan: _Retarget, signals: dict) -> _RenderedRetarget:
        key = self._tempo(signals)
        interval, loops, bpm = self._render_loop_for(
            plan.theme, plan.params, plan.buf, plan.render, plan.beats, key, signals
        )
        plan.heard = dict(signals)
        lcd = self._lcd_job(plan.pump, plan.lcd, plan.lcd_slots, signals)
        return _RenderedRetarget(key, interval, loops, bpm, lcd)

    def upload_retarget(self, plan: _Retarget, rendered: _RenderedRetarget) -> None:
        with self._transport_lock:
            if self._transport is None:
                names = ", ".join(d.name for d in plan.devices)
                raise WirelessUploadError(f"wireless profile was not applied to devices: {names}")
            self._busy.set()
            try:
                self._upload_devices(
                    plan.devices,
                    plan.rf,
                    rendered.interval,
                    rendered.loops,
                    lcd=rendered.lcd,
                    confirmed_switch=True,
                )
            finally:
                self._busy.clear()
        plan.tempo_key = rendered.key
        plan.next_upload = self._clock() + plan.refresh_s
        plan.next_lcd = self._clock() + self.lcd_interval if rendered.lcd is not None else 0.0
        plan.last_bpm = rendered.bpm

    def update_render(self, theme, render: Callable, params: dict, lcd: dict | None = None) -> None:
        """Refresh rendering settings without changing the selected devices or loop buffer."""
        display = self._display(lcd, params, self.targets, self.pump)
        self.theme, self.params = theme, params
        self._looper.render = render
        self.lcd_cfg = lcd
        self.lcd = display
        self.lcd_slots = self._slots(lcd)
        self._tempo_key = None
        self._settle_until = self._clock() + self.settle_s

    def open(self) -> None:
        t = self._factory()  # UsbTransport.for_master returns it already open
        if self._fan_check is not None and isinstance(t, DryRunTransport):
            t.fan_check = self._fan_check
        if isinstance(t, DryRunTransport) and not t.is_open:
            t.open()
        self._transport = t
        self._stop.clear()
        self._thread = threading.Thread(target=self._worker, name="podle-wireless", daemon=True)
        self._thread.start()

    def send(self, frames: dict[str, np.ndarray]) -> None:
        if self._suspended.is_set():
            return
        now = self._clock()
        self._follow(now)
        if now >= self._next_lcd:
            job = self._lcd_job(self.pump, self.lcd, self.lcd_slots, self.signals)
            if job is not None:
                self._next_lcd = now + self.lcd_interval
                self._queue(("lcd", job))
        if self._busy.is_set() or now < self._settle_until:
            return
        key = self._tempo()
        if self._due(key, now):
            self._tempo_key = key
            self._last_upload = now
            self._next_upload = now + self.refresh_s
            self._sent.update(self._live)
            self._queue(("loop", self._render_loop(key)))

    def _follow(self, now: float) -> None:
        """Keep `_live` up to date: loudness averaged, on/off signals as they are."""
        last, self._followed = self._followed, now
        k = 1.0 if last is None else 1.0 - math.exp(-max(now - last, 0.0) / SMOOTH_S)
        live, signals = self._live, self.signals
        for key in live:
            x = signals.get(key, 0.0)
            live[key] = x if key.startswith(("voice.", "focus.")) else live[key] + (x - live[key]) * k

    def _due(self, key: tuple, now: float) -> bool:
        """Is a new loop worth an upload now? See the module docstring for the rules."""
        old = self._tempo_key
        if old is None:  # nothing uploaded yet, or the user changed something
            return True
        if key != self._new_key:
            self._new_key, self._new_key_since = key, now
        if now - self._last_upload < max(MIN_GAP_S, 2.0 * self.stats.last_send_ms / 1000.0):
            return False
        if self._failed or (key == old and key[0] == "bpm" and now >= self._next_upload):
            return True
        if key != old and now - self._new_key_since >= TEMPO_HOLD_S:
            return True
        live, sent = self._live, self._sent
        for name in self.watch:
            if abs(live[name] - sent[name]) >= STEP:
                return True
        return False

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        try:
            with self._transport_lock:
                if self._transport is not None:
                    self._transport.close()
                    self._transport = None
            if thread is not None:
                thread.join(timeout=5.0)
                self._thread = None
        finally:
            if self.aio is not None:
                self.aio.release()

    # -- rendering (engine thread) ------------------------------------------------
    def _tempo(self, signals: dict | None = None) -> tuple:
        s = self.signals if signals is None else signals
        old = self._tempo_key
        locked = old is not None and old[0] == "bpm"
        bpm = s.get("bpm", 0.0)
        # A beat once found is kept through a passage where it is harder to hear.
        conf = self.min_conf * (0.6 if locked else 1.0)
        if s.get("silent", 0.0) >= 1.0 or s.get("bpm_conf", 0.0) < conf or bpm <= 0:
            return ("free",)
        if locked and abs(bpm - old[1]) < SAME_BPM:
            return old
        return ("bpm", round(bpm))

    def _render_loop(self, key: tuple) -> tuple[float, dict[str, bytes]]:
        interval, loops, bpm = self._render_loop_for(
            self.theme, self.params, self.buf, self._looper.render, self.beats, key,
            {**self.signals, **self._live},
        )
        self.stats.last_bpm = bpm
        return interval, loops

    def _render_loop_for(
        self,
        theme,
        params: dict,
        buf: LoopBuffer,
        render: Callable,
        beats: int,
        key: tuple,
        signals: dict,
    ) -> tuple[float, dict[str, np.ndarray], float]:
        snapshot = dict(signals)
        snapshot["beat"] = snapshot["onset"] = 0.0
        speaking = snapshot.get("voice.speaking", 0.0) > 0.0
        snapshot["voice"] = 0.0
        bpm = float(key[1]) if key[0] == "bpm" else 0.0
        buf.interval = beats * 60.0 / bpm / buf.frames if bpm else 0.1
        period = buf.period
        now = self._rendered_at = self._clock()
        if self._origin is None:
            self._origin = now
        # On a whole frame: an unchanged look is then the same frames again, only started elsewhere.
        start = round((now - self._origin) / buf.interval) % buf.frames * buf.interval
        shift = 0.0
        if bpm:  # move the loop's beats onto the song's, by at most half a beat
            behind = signals.get("beat_phase", 0.0) - start * bpm / 60.0
            shift = round((behind - round(behind)) * 60.0 / bpm / buf.interval) * buf.interval

        def at(t):
            if bpm:
                beat_shape((t + shift) % period, bpm, period, signals, snapshot)
            if speaking:
                snapshot["voice"] = speech_shape(t, period)
            return snapshot

        fitted = fit_to_loop(theme, params, period)
        data = buf.render(SimpleNamespace(render=render), fitted, signals_at=at, start=start)
        # Each device starts its loop when its own upload lands, so it starts that much further on.
        loops = {
            name: np.roll(arr, -round(self._lead_for(name, buf.frames) / buf.interval), axis=0)
            for name, arr in data.items()
        }
        return buf.interval, loops, bpm

    def _lead_for(self, name: str, frames: int) -> float:
        """The delay measured for this device, scaled to a loop of `frames`: compressing is most of it."""
        measured, lead = self._lead.get(name, (frames, 0.0))
        return min(lead * frames / measured, MAX_LEAD_S)

    def _resolve_targets(
        self, targets: list[str] | None, rf_devices: dict, unavailable: dict[str, str]
    ) -> tuple[list[Device], dict, str, int]:
        """The targets we can really drive, plus why each of the others is out.

        A device L-Connect no longer has bound cannot be driven at all, so leaving it out is the
        only thing that can be done with it. Refusing the whole run instead would take the rest of
        the case down with it, which is worse and harder to see; `self.unavailable` carries the
        reason so the control site can name it on the fan it belongs to.
        """
        wanted = set(targets or ())
        devices = [d for d in self._all_devices if not wanted or d.selectors() & wanted]
        if not devices:
            raise ValueError(f"wireless targets {targets} match no device")
        selected = {d.name: rf_devices[d.mac.lower()] for d in devices if d.name not in unavailable}
        if not selected:
            raise ValueError(
                "no wireless device can be driven: "
                + "; ".join(f"{name}: {why}" for name, why in unavailable.items())
            )
        masters = {r.master_mac for r in selected.values()}
        if len(masters) != 1:
            raise ValueError(f"targets span several masters: {masters}")
        return [d for d in devices if d.name in selected], selected, masters.pop(), next(iter(selected.values())).channel

    def _unavailable(self, rf_devices: dict) -> dict[str, str]:
        """Device name -> why L-Connect's registry says we can't drive it."""
        out = {}
        for d in self._all_devices:
            r = rf_devices.get(d.mac.lower())
            if r is None:
                out[d.name] = f"gone from L-Connect's registry ({d.mac})"
            elif not r.bound:
                out[d.name] = f"not bound in L-Connect ({d.mac})"
            elif r.led_num != d.led_count:
                out[d.name] = f"devices.toml has {d.led_count} LEDs, L-Connect has {r.led_num}"
        return out

    def _lcd_settings(self, cfg: dict) -> AioSettings:
        def rgb(key, default):
            h = cfg.get(key)
            return tuple(int(h.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4)) if h else default

        allowed = {"design", "brightness", "rotation", "page_seconds", "pump_code"} | {f"show_{k}" for k in (*LCD_SLOTS, "fan_speed", "pump_temp")}
        kw = {k: v for k, v in cfg.items() if k in allowed}
        return AioSettings(
            label_rgb=rgb("label_color", (255, 255, 255)),
            value_rgb=rgb("value_color", (255, 255, 255)),
            unit_rgb=rgb("unit_color", (255, 255, 255)),
            **kw,
        )

    # -- the pump's LCD block ------------------------------------------------------
    @property
    def pump_owner(self) -> str | None:
        """Who manages the pump speed, or None while a profile's [lcd] pump_code decides it."""
        return self.aio.owner if self.aio is not None else None

    @property
    def display_pump_code(self) -> int | None:
        """The pump speed the screen updates hold, or None while they send none or cooling owns it."""
        if self.pump is None or self.lcd is None or self.pump_owner is not None:
            return None
        return DEFAULT_PUMP_CODE if self.lcd.pump_code is None else self.lcd.pump_code

    def manage_pump(self, owner: str) -> None:
        """Make `owner` the only source of pump speed (full speed until it asks otherwise).

        Refused when the run promised to leave the pump alone, when the pump is not targeted, when
        the active [lcd] names its own pump_code, or when someone else already manages it.
        """
        if self.aio is None or self.pump is None:
            raise PumpConflict("no pump is targeted, so there is no pump speed to manage")
        if self.lcd is not None and self.lcd.pump_code is not None:
            raise PumpConflict(
                f"[lcd] pump_code {self.lcd.pump_code} already sets the pump speed; drop it before {owner!r} can manage it"
            )
        self.aio.manage_pump(owner)

    def request_pump(self, code: int, owner: str) -> None:
        """The managing owner's next pump code; it goes out in the owner's next block (`write_cooling`)."""
        if self.aio is None:
            raise PumpConflict("no pump is targeted, so there is no pump speed to manage")
        self.aio.request_pump(code, owner)

    def manage_cooling(self, fan_check: Callable[[bytes, int, int], None]) -> None:
        """Let cooling write through this output: the pump is its own, and fan commands must pass `fan_check`.

        Call it before `open`. Only a dry-run transport takes the check; the USB one refuses every fan command.
        """
        self.manage_pump(COOLING)
        self._fan_check = fan_check

    def write_cooling(self, fans: list, pump_code: int | None) -> None:
        """Write cooling's fan commands and pump block now, ahead of any lighting (cooling thread).

        It doesn't go through the job queue, so a paused, failed or stalled lighting run can't hold it up.
        This is the only sender of a managed pump's block; with `pump_code` None the pump is not written.
        """
        if pump_code is not None:
            self.request_pump(pump_code, COOLING)
        with self._transport_lock.urgent():
            if self._transport is None:
                raise RuntimeError("the wireless output is not open")
            for cmd in fans:
                self._transport.write_fan(cmd.payload, cmd.channel, cmd.rx_type)
            if pump_code is not None:
                if self.pump is None:
                    raise PumpConflict("the pump is not driven by this run")
                self._write_lcd(self.rf, (self.pump, self.lcd, self._lcd_readings(self.lcd_slots, self.signals)))

    def _pump_targeted(self, targets: list[str] | None) -> bool:
        wanted = set(targets or ())
        return any(d.kind == "pump" and (not wanted or d.selectors() & wanted) for d in self._all_devices)

    def _display(
        self, lcd: dict | None, params: dict, targets: list[str] | None, pump: Device | None
    ) -> AioSettings | None:
        """The [lcd] intent, or the default screen without one: None when this run sends neither.

        Checked whenever the pump is targeted, even while it can't be driven now.
        """
        if not self._pump_targeted(targets) or not (lcd or self._live_readings):
            return None
        display = self._lcd_settings(lcd) if lcd else default_display(params.get("palette", {}))
        self.aio.check_display(display)
        return display if pump is not None else None

    def _slots(self, lcd: dict | None) -> dict | None:
        """Which signal drives each [lcd] number, or None for the default screen's live PC readings."""
        if not lcd and self._live_readings is not None:
            return None
        return {k: (lcd or {}).get(k) for k in LCD_SLOTS}

    def _lcd_job(self, pump: Device | None, display: AioSettings | None, slots: dict | None, signals: dict):
        """What lighting's next LCD block is made of: (pump, display intent, readings), or None for no block.

        The block itself is composed only when it is written. A managed pump's block is never lighting's to send.
        """
        if pump is None or self.aio is None or display is None or self.pump_owner is not None:
            return None
        return pump, display, self._lcd_readings(slots, signals)

    @staticmethod
    def _lcd_readings(slots: dict | None, signals: dict) -> dict | None:
        """The signal-driven numbers. None: the PC's readings, which `_write_lcd` takes at the last moment."""
        if slots is None:
            return None
        vals = {}
        for slot, src in slots.items():
            if not src:
                vals[slot] = 0.0
                continue
            key, _, scale = str(src).partition("*")
            vals[slot] = float(signals.get(key.strip(), 0.0)) * (float(scale) if scale else 1.0)
        return vals

    def _queue(self, job) -> None:
        if self._suspended.is_set():
            return
        with self._jobs_lock:
            if self._suspended.is_set():
                return
            self._jobs[job[0]] = job
        self._wake.set()

    # -- worker thread ------------------------------------------------------------
    def _worker(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(0.5)
            self._wake.clear()
            while not self._stop.is_set():
                with self._jobs_lock:
                    if self._suspended.is_set() or not self._jobs:
                        break
                    kind, payload = self._jobs.pop("lcd", None) or self._jobs.pop("loop")
                try:
                    with self._transport_lock:
                        self._busy.set()
                        try:
                            if self._stop.is_set() or self._suspended.is_set() or self._transport is None:
                                continue
                            if kind == "loop":
                                self._failed = True
                                self._upload(*payload)
                                self._failed = False
                            else:
                                self._write_lcd(self.rf, payload)
                        finally:
                            self._busy.clear()
                except _Superseded:
                    pass
                except Exception as e:  # keep running; surface in stats
                    self.stats.errors.append(f"{kind}: {type(e).__name__}: {e}")

    def _upload(self, interval_s: float, loops: dict[str, np.ndarray]) -> None:
        self._upload_devices(self.devices, self.rf, interval_s, loops, between=self._write_waiting_lcd)

    def _write_waiting_lcd(self) -> None:
        """An LCD block that came due during a loop upload goes out now, not after the last device."""
        with self._jobs_lock:
            job = self._jobs.pop("lcd", None)
        if job is not None:
            try:
                self._write_lcd(self.rf, job[1])
            except Exception as e:  # its own failure, not the loop's
                self.stats.errors.append(f"lcd: {type(e).__name__}: {e}")

    def _upload_devices(
        self,
        devices: list[Device],
        rf: dict,
        interval_s: float,
        loops: dict[str, np.ndarray],
        *,
        lcd: tuple[Device, AioSettings | None, dict | None] | None = None,
        confirmed_switch: bool = False,
        between: Callable[[], None] | None = None,
    ) -> None:
        start = time.perf_counter()
        effects, bits = self._encode_loops(devices, interval_s, loops, between)
        sending = time.perf_counter()
        completed = []
        touched = []
        for i, d in enumerate(devices):
            self._transport_lock.yield_to_urgent()
            try:
                self._upload_device(d, rf[d.name], effects[d.name])
                touched.append(d.name)
                if lcd is not None and d.name == lcd[0].name:
                    self._write_lcd(rf, lcd)
                completed.append(d.name)
                frames = len(loops[d.name])
                lead = min(max(self._clock() - self._rendered_at, 0.0), MAX_LEAD_S)
                measured, last = self._lead.get(d.name, (frames, lead))
                self._lead[d.name] = (frames, 0.5 * (last + lead) if measured == frames else lead)
                if between is not None:
                    between()
            except Exception as e:
                if isinstance(e, _DeviceUploadError) and e.transmission_started:
                    touched.append(d.name)
                missing = [item.name for item in devices[i:]]
                if confirmed_switch and touched:
                    received = ", ".join(completed) or "none"
                    raise WirelessPartialUploadError(
                        "wireless switch did NOT complete; "
                        f"devices that received the new profile: {received}; "
                        f"devices that did not: {', '.join(missing)}; "
                        "the reported active profile does not advance and is known to be wrong for: "
                        f"{', '.join(touched)}; re-apply a profile"
                    ) from e
                if confirmed_switch:
                    raise WirelessUploadError(
                        "wireless switch did NOT complete; devices that received the new profile: none; "
                        f"devices that did not: {', '.join(missing)}; "
                        "the reported active profile does not advance; re-apply a profile"
                    ) from e
                raise WirelessUploadError(f"wireless upload failed for devices: {', '.join(missing)}") from e
        self.stats.uploads += 1
        self.stats.colour_bits = bits
        now = time.perf_counter()
        self.stats.last_upload_ms, self.stats.last_send_ms = (now - start) * 1000.0, (now - sending) * 1000.0

    def _write_lcd(self, rf: dict, job: tuple[Device, AioSettings | None, dict | None]) -> None:
        """Compose the pump's block now, from the latest pump request, and write it."""
        pump, display, readings = job
        if readings is None:
            display, readings = with_readings(display, self._live_readings())
        r = rf[pump.name]
        route = AioRoute(parse_mac(r.mac), parse_mac(r.master_mac), r.rx_type, r.channel)
        block = self.aio.compose(display, route, **readings)
        for pkt in block.usb_packets():
            self._transport.write(pkt)
        self.stats.lcd_updates += 1

    def _encode_loops(
        self,
        devices: list[Device],
        interval_s: float,
        loops: dict[str, np.ndarray],
        between: Callable[[], None] | None = None,
    ) -> tuple[dict[str, Effect], dict[str, int]]:
        """Compress every device's loop before the first byte of any of them goes out.

        Compressed size is not known until it is compressed, and the devices have no atomic
        multi-device commit. Encoding device by device as we upload would therefore let a loop that
        is too big for the last device land only after the earlier ones already switched, leaving
        half the case on the old profile. Encoding everything first makes that a clean refusal with
        nothing sent. Only a background loop passes `between`: it is called now and then while that takes
        its time, and the loop is dropped as soon as uploads are suspended.
        """
        effects, bits = {}, {}
        pool = ThreadPoolExecutor(ENCODERS, thread_name_prefix="podle-encode")
        try:
            fitted = {d.name: pool.submit(fit_loop, loops[d.name]) for d in devices}
            waiting = set(fitted.values())
            while waiting:
                waiting = wait(waiting, timeout=LCD_CHECK_S).not_done
                self._transport_lock.yield_to_urgent()  # compressing a big loop takes a while
                if between is not None:
                    if self._suspended.is_set():
                        raise _Superseded
                    between()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        for d in devices:
            loop = loops[d.name]
            names = ", ".join(item.name for item in devices)
            try:
                data, used = fitted[d.name].result()
            except ValueError as e:
                raise WirelessUploadError(
                    f"wireless loop was not sent to any of {names}: {d.name}'s loop "
                    f"({loop.shape[0]} frames x {loop.shape[1]} LEDs) does not fit: {e}"
                ) from e
            except Exception as e:
                raise WirelessUploadError(
                    f"wireless loop was not sent to any of {names}: encoding {d.name}'s loop failed: "
                    f"{type(e).__name__}: {e}"
                ) from e
            frames, leds, _ = loop.shape
            effects[d.name] = Effect(new_effect_index(), frames, leds, interval_s * 1000.0, data)
            bits[d.name] = used
        return effects, bits

    def _upload_device(self, device: Device, rf, eff: Effect) -> None:
        transmission_started = False

        def mark_transmission_started() -> None:
            nonlocal transmission_started
            transmission_started = True

        try:
            h = EffectHeader(
                device_mac=parse_mac(rf.mac),
                master_mac=parse_mac(rf.master_mac),
                effect_index=eff.effect_index,
                total_frame=eff.total_frame,
                led_num=eff.led_num,
                interval_ms=eff.interval_ms,
            )
            execute(
                upload_plan(h, eff.compressed, rf.channel, rf.rx_type),
                self._transport,
                before_write=mark_transmission_started,
            )
        except Exception as e:
            raise _DeviceUploadError(transmission_started, device.name) from e
