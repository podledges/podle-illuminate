"""Per-app audio level from the Windows volume mixer. Publishes `app.<group>` in 0..1.

Each app's peak meter (the bar in the Windows volume mixer) is polled ~30x per second,
smoothed with a fast attack / slow release, and auto-gained so quiet apps still move the lights.
The session list is refreshed every 2 s, so apps that start later are picked up.
"""

from __future__ import annotations

import math
import threading
import time

from podle.apps import AppGroups, load_apps
from podle.signals.base import Signal

POLL_S = 1 / 30
REFRESH_S = 2.0


class Envelope:
    """Attack/release smoother plus a slow peak follower for auto-gain."""

    def __init__(self, attack_s: float = 0.03, release_s: float = 0.25, agc_release_s: float = 10.0):
        self.attack_s, self.release_s, self.agc_release_s = attack_s, release_s, agc_release_s
        self.value = 0.0
        self.peak = 0.05

    def update(self, x: float, dt: float) -> float:
        tau = self.attack_s if x > self.value else self.release_s
        self.value += (x - self.value) * (1.0 - math.exp(-dt / tau))
        self.peak = max(self.value, 0.05, self.peak * math.exp(-dt / self.agc_release_s))
        return min(self.value / self.peak, 1.0)


class AppAudio(Signal):
    name = "app_audio"

    def __init__(self, apps: AppGroups | None = None) -> None:
        super().__init__()
        self.apps = apps or load_apps()
        self._keys = {g: f"app.{g}" for g in self.apps.groups}
        self.values.update({k: 0.0 for k in self._keys.values()})
        self._env = {g: Envelope() for g in self.apps.groups}
        self.sessions: dict[str, float] = {}  # exe -> raw peak, for `illuminate monitor`
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        import pycaw.pycaw  # noqa: F401  (fail fast with a clear ImportError)

        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="podle-app-audio", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def feed(self, peaks_by_group: dict[str, float], dt: float) -> None:
        """Update from raw per-group peaks (0..1). Separate from capture so tests can drive it."""
        for g, key in self._keys.items():
            self.values[key] = self._env[g].update(peaks_by_group.get(g, 0.0), dt)

    def _run(self) -> None:
        import comtypes
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

        comtypes.CoInitialize()
        try:
            meters: list[tuple[str, object]] = []
            next_refresh = 0.0
            last = time.perf_counter()
            while not self._stop.wait(POLL_S):
                now = time.perf_counter()
                if now >= next_refresh:
                    next_refresh = now + REFRESH_S
                    meters = []
                    for s in AudioUtilities.GetAllSessions():
                        if s.Process is None:
                            continue
                        try:
                            m = s._ctl.QueryInterface(IAudioMeterInformation)
                        except comtypes.COMError:
                            continue
                        meters.append((s.Process.name(), m))
                peaks: dict[str, float] = {}
                sessions: dict[str, float] = {}
                for exe, m in meters:
                    try:
                        p = float(m.GetPeakValue())
                    except comtypes.COMError:
                        continue
                    sessions[exe] = max(sessions.get(exe, 0.0), p)
                    g = self.apps.group_of(exe)
                    if g is not None:
                        peaks[g] = max(peaks.get(g, 0.0), p)
                self.sessions = sessions
                self.feed(peaks, now - last)
                last = now
        finally:
            comtypes.CoUninitialize()
