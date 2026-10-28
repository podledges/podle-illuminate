"""Which app is in front. Publishes `focus.<group>` = 1.0 for the focused group (see apps.toml).

`current` holds the focused .exe name for anything that wants the raw value (rules, monitor).
Uses plain Win32 calls through ctypes; polls 4x per second on a background thread.
"""

from __future__ import annotations

import ctypes
import os
import threading
from ctypes import wintypes

from podle.apps import AppGroups, load_apps
from podle.signals.base import Signal

POLL_S = 0.25
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def foreground_exe() -> str:
    """The .exe name of the foreground window's process, or '' if unknown."""
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value)
    finally:
        kernel32.CloseHandle(h)


class Focus(Signal):
    name = "focus"

    def __init__(self, apps: AppGroups | None = None, probe=foreground_exe) -> None:
        super().__init__()
        self.apps = apps or load_apps()
        self._keys = {g: f"focus.{g}" for g in self.apps.groups}
        self.values.update({k: 0.0 for k in self._keys.values()})
        self.current = ""
        self._probe = probe
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll(self) -> None:
        exe = self._probe()
        if exe == self.current:
            return
        self.current = exe
        group = self.apps.group_of(exe)
        for g, key in self._keys.items():
            self.values[key] = 1.0 if g == group else 0.0

    def start(self) -> None:
        self.poll()
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="podle-focus", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            try:
                self.poll()
            except OSError:
                pass
