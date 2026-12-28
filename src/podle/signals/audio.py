"""System audio: whatever the selected Windows output device is playing, via WASAPI loopback.

Publishes the same keys as `fake_audio` plus bands, tempo and silence; see `analysis.py`.
Capture and analysis run on one background thread; read() just returns the shared dict.

It follows the device picked in Windows, also when that changes while running (checked every
`CHECK_S`). A virtual or spatial device plays through a real one, and its own loopback can be all
zeros while it does. THX Spatial stores which output is selected inside it, so that one is listened
to directly, and followed when it changes. For any other such device, or when what THX stored is out
of date, `_Capture` finds the device that really carries the sound: the one whose volume meter moves
with the selected device's meter. It never goes by a device's name, and it never takes a device whose meter
did not match: the lights stay quiet instead, and it says so once per search on stderr.

`status()` says in plain words which device is heard, for the control site and `illuminate monitor`.
"""

from __future__ import annotations

import sys
import threading
import time
from collections import deque
from typing import Callable

import numpy as np

from podle.signals.analysis import KEYS, AudioAnalyzer
from podle.signals.base import Signal

HOP = 1024
IDLE_S = 0.005  # sleep when no block is ready; a block is ~21 ms
STARVED_S = 0.15  # no block for this long means nothing is playing (loopback just stops delivering)
CHECK_S = 0.5  # how often the selected device and the device list are looked at
RETRY_S = 1.0  # wait after a failure before opening everything again
AUDIBLE = 1e-5  # a sample or meter peak above this is sound, not a silent stream
SILENT_S = 0.5  # a loopback silent this long while its device plays is not carrying the sound
METER_S = 0.03  # meter sampling while looking for the device that carries it
MATCH_S = 0.25  # how often the collected meters are compared
WATCH_S = 2.0  # meter history compared to find that device
MATCH = 0.5  # how alike two meters must move (correlation) to be the same sound
MATCH_LAG = 12  # samples either way: a wireless headset plays later than the device that feeds it
REPORT_S = 6.0  # a search with no match for this long says why


class _DevicesChanged(Exception):
    """Windows' selected device or device list is not what this capture was opened for."""


def meter_match(a: np.ndarray, b: np.ndarray, max_lag: int = MATCH_LAG) -> float:
    """How alike two meter histories move, 0..1: the best correlation over a small shift either way."""
    best = 0.0
    n = len(a)
    for lag in range(-max_lag, max_lag + 1):
        x, y = a[max(0, lag): n + min(0, lag)], b[max(0, -lag): n + min(0, -lag)]
        if len(x) < 8:
            continue
        x, y = x - x.mean(), y - y.mean()
        scale = float(np.sqrt((x @ x) * (y @ y)))
        if scale > 1e-12:
            best = max(best, float(x @ y) / scale)
    return best


class _Capture:
    """One selected device, its loopback, and - when that is silent - the device carrying its sound."""

    def __init__(self, backend, values: dict, now: float):
        self.backend, self.values = backend, values
        self.endpoints = backend.endpoints()
        self.selected_id = backend.selected()
        self.selected = next((e for e in self.endpoints if e.id == self.selected_id), None)
        if self.selected is None:
            raise OSError("Windows has no output device selected")
        self.own = None  # the selected device's own loopback
        self.carrier = None  # the endpoint carrying its sound instead, and that one's loopback
        self.via = None
        self.playing = False  # what the selected device's meters say
        self.looking = False
        self.last_sound = now - 60.0  # when a heard block last had sound in it
        self._own_sound = now
        self._via_sound = now
        self._last_block = now
        self._next_check = now
        self._next_meter = self._next_match = 0.0
        self._looking_since = 0.0
        self._reported = False
        self._meters: deque = deque(maxlen=int(WATCH_S / METER_S))
        self._block = np.zeros(HOP, np.float32)
        self._analyzer: AudioAnalyzer | None = None
        self._through = backend.plays_through(self.selected_id)
        self.own = backend.open(self.selected, self.endpoints)
        self._listen_at(self.own.rate)
        target = next((e for e in self.endpoints if e.id == self._through and e != self.selected), None)
        if target is not None:
            try:
                self._use(target, now)
            except BaseException:
                self.close()
                raise

    def close(self) -> None:
        for stream in (self.via, self.own):
            if stream is not None:
                stream.close()
        self.via = self.own = None

    def _listen_at(self, rate: int) -> None:
        self._analyzer = AudioAnalyzer(rate, HOP)
        self._analyzer.values = self.values  # write straight into the dict the engine reads
        self._block_s = HOP / rate

    def _use(self, endpoint, now: float) -> None:
        """Listen to `endpoint` for the selected device's sound."""
        stream = self.backend.open(endpoint, self.endpoints)
        if self.via is not None:
            self.via.close()
        self.via, self.carrier = stream, endpoint
        self._via_sound = self._last_block = now
        self._listen_at(stream.rate)

    def step(self, now: float) -> bool:
        """Take what is ready. False when there was nothing, so the caller can sleep."""
        if now >= self._next_check:
            self._next_check = now + CHECK_S
            self._check()
        # The selected device's loopback stays open and read even while another one is used, so the
        # moment it carries sound again we are back on it.
        got = self._take(self.own, now, use=self.via is None)
        if self.via is not None:
            got = self._take(self.via, now, use=True) or got
            if self._own_sound == now:
                self._drop_carrier()
        if now - self._last_block > STARVED_S:
            self._last_block += self._block_s  # stand in for the blocks that didn't come, in real time
            self._block.fill(0.0)
            self._analyzer.process(self._block)
        self._find_carrier(now)
        return got

    def _check(self) -> None:
        backend = self.backend
        if (
            backend.selected() != self.selected_id
            or backend.endpoints() != self.endpoints
            or backend.plays_through(self.selected_id) != self._through
        ):
            raise _DevicesChanged
        self.playing = (
            backend.peak(self.selected_id) > AUDIBLE or backend.session_peak(self.selected_id) > AUDIBLE
        )

    def _take(self, stream, now: float, use: bool) -> bool:
        got = False
        while stream.available() >= HOP:
            got = True
            stream.read(self._block)
            if float(np.abs(self._block).max()) > AUDIBLE:
                if stream is self.own:
                    self._own_sound = now
                else:
                    self._via_sound = now
                if use:
                    self.last_sound = now
            if use:
                self._last_block = now
                self._analyzer.process(self._block)
        return got

    def _drop_carrier(self) -> None:
        self.via.close()
        self.via = self.carrier = None
        self._listen_at(self.own.rate)

    def _find_carrier(self, now: float) -> None:
        """While the selected device plays and what we hear is silent, find who carries the sound."""
        heard = self._own_sound if self.via is None else self._via_sound
        if not self.playing or now - heard < SILENT_S:
            self.looking = False
            return
        if not self.looking:
            self.looking, self._looking_since, self._next_meter = True, now, now
            self._reported = False
            self._meters.clear()
        if now < self._next_meter:
            return
        self._next_meter = now + METER_S
        self._meters.append([self.backend.peak(e.id) for e in self.endpoints])
        if len(self._meters) < self._meters.maxlen or now < self._next_match:
            return
        self._next_match = now + MATCH_S
        found = self._carrier()
        if found is None and not self._reported and now - self._looking_since > REPORT_S:
            self._reported = True
            print(
                f"audio: {self.selected.label} is playing, but its sound can't be heard and no other device's "
                "meter moves with it; the lights stay quiet",
                file=sys.stderr,
            )
        if found is None or found == self.carrier:
            return
        self._use(found, now)
        self.looking = False

    def _carrier(self):
        history = np.array(self._meters)
        mine = history[:, self.endpoints.index(self.selected)]
        score, _, best = max(
            (
                (meter_match(mine, history[:, i]), i, e)
                for i, e in enumerate(self.endpoints)
                if e != self.selected and history[:, i].max() > AUDIBLE
            ),
            default=(0.0, 0, None),
        )
        return best if score >= MATCH else None


def _windows():
    from podle.signals.loopback import WindowsLoopback

    return WindowsLoopback()


class SystemAudio(Signal):
    name = "audio"

    def __init__(self, backend: Callable | None = None, clock: Callable[[], float] = time.perf_counter) -> None:
        super().__init__()
        self.values.update({k: 0.0 for k in KEYS})
        self.values["silent"] = 1.0
        self.error = ""
        self._backend = backend
        self._clock = clock
        self._capture: _Capture | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._backend is None:
            import pyaudiowpatch  # noqa: F401  (fail fast with a clear ImportError)
            import pycaw.pycaw  # noqa: F401

        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="podle-audio", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    @property
    def device_name(self) -> str:
        """The selected device, and the one it is really heard on: "WH-1000XM6" or "THX Spatial -> WH-1000XM6"."""
        capture = self._capture
        if capture is None:
            return ""
        selected, carrier = capture.selected, capture.carrier
        return selected.label if carrier is None else f"{selected.label} -> {carrier.label}"

    def status(self) -> dict:
        """Which device is heard and how that is going. Read from any thread.

        `state`: "starting", "hearing", "silent" (nothing is playing), "searching" (the selected device
        plays, but no sound of it can be heard yet) or "failed" (`error` says why; it keeps retrying).
        """
        capture, error = self._capture, self.error
        out = {"state": "failed" if error else "starting", "device": None, "error": error or None}
        if capture is None or error:
            return out
        out["device"] = self.device_name
        if self._clock() - capture.last_sound < 2.0:
            out["state"] = "hearing"
        else:
            out["state"] = "searching" if capture.playing else "silent"
        return out

    # -- capture thread ------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._listen()
            except _DevicesChanged:
                continue  # open the new selection right away
            except Exception as e:  # unplugged, no device, a driver that said no: say so, then try again
                self.error = f"{type(e).__name__}: {e}"
                self._quiet()
                self._stop.wait(RETRY_S)

    def _listen(self) -> None:
        """Follow one selected device until it changes, fails, or we stop."""
        backend = (self._backend or _windows)()
        capture = None
        try:
            capture = _Capture(backend, self.values, self._clock())
            self._capture, self.error = capture, ""
            while not self._stop.is_set():
                if not capture.step(self._clock()):
                    self._stop.wait(IDLE_S)
        finally:
            try:
                if capture is not None:
                    capture.close()
            finally:
                backend.close()

    def _quiet(self) -> None:
        for key in KEYS:
            self.values[key] = 1.0 if key == "silent" else 0.0
