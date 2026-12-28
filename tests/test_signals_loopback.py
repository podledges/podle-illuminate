"""Which device the lights listen to: the selected one, THX's own pick, or whoever carries the sound.

A fake Windows on a fake clock: no audio device, no registry, nothing recorded.
"""

import math

import numpy as np
import pytest

from podle.signals import audio
from podle.signals.audio import HOP, SystemAudio, _Capture, _DevicesChanged
from podle.signals.analysis import KEYS
from podle.signals.loopback import Endpoint

RATE = 48000
SPEAKERS = Endpoint("id-speakers", "Speakers (Realtek Audio)")
VIRTUAL = Endpoint("id-virtual", "Speakers (THX Spatial)")
HEADSET = Endpoint("id-headset", "Headphones (WH-1000XM6)")
TV = Endpoint("id-tv", "LG TV (NVIDIA High Definition Audio)")


class FakeStream:
    rate = RATE

    def __init__(self, win, endpoint):
        self.win, self.endpoint, self.pos, self.closed = win, endpoint, win.now, False

    def available(self):
        if self.endpoint.id not in self.win.delivers:
            self.pos = self.win.now  # WASAPI delivers nothing at all while a device is idle
            return 0
        return int((self.win.now - self.pos) * RATE)

    def read(self, out):
        t = self.pos + np.arange(out.size) / RATE
        self.pos += out.size / RATE
        out[:] = 0.3 * np.sin(2 * np.pi * 220 * t) if self.endpoint.id in self.win.audible else 0.0

    def close(self):
        self.closed = True


class FakeWindows:
    def __init__(self, endpoints, selected, through=""):
        self.list, self.pick, self.through = list(endpoints), selected.id, through
        self.now = 100.0
        self.delivers, self.audible = set(), set()  # loopbacks that deliver blocks / non-zero ones
        self.meter = {}  # id -> f(t)
        self.sessions = set()
        self.streams, self.closed = [], 0

    def __call__(self):
        return self

    def endpoints(self):
        return list(self.list)

    def selected(self):
        return self.pick

    def plays_through(self, endpoint_id):
        return self.through if endpoint_id == VIRTUAL.id else ""

    def peak(self, endpoint_id):
        return self.meter.get(endpoint_id, lambda t: 0.0)(self.now)

    def session_peak(self, endpoint_id):
        return 0.7 if endpoint_id in self.sessions else 0.0

    def open(self, endpoint, endpoints):
        self.streams.append(FakeStream(self, endpoint))
        return self.streams[-1]

    def close(self):
        self.closed += 1

    def plays(self, endpoint, heard=True, meter=None):
        self.delivers.add(endpoint.id)
        if heard:
            self.audible.add(endpoint.id)
        self.meter[endpoint.id] = meter or music


def music(t):
    return 0.3 + 0.2 * math.sin(7 * t) * math.sin(2.3 * t)


def other(t):
    return 0.4 + 0.2 * math.sin(11.1 * t + 1) * math.sin(0.9 * t)


def capture(win):
    values = {k: 0.0 for k in KEYS}
    return _Capture(win, values, win.now)


def run(cap, win, seconds):
    for _ in range(int(seconds / 0.01)):
        win.now += 0.01
        cap.step(win.now)


def test_an_ordinary_device_is_heard_on_its_own_loopback():
    win = FakeWindows([SPEAKERS, TV], SPEAKERS)
    win.plays(SPEAKERS)
    cap = capture(win)
    run(cap, win, 3)
    assert cap.carrier is None and cap.values["silent"] == 0.0 and cap.values["level"] > 0.5


def test_thx_is_heard_on_the_output_selected_inside_thx():
    win = FakeWindows([VIRTUAL, TV, HEADSET], VIRTUAL, through=HEADSET.id)
    win.plays(VIRTUAL, heard=False)
    win.plays(HEADSET)
    win.plays(TV)  # just as loud, and moving alike: what THX says decides, not a guess
    cap = capture(win)
    run(cap, win, 0.2)
    assert cap.carrier == HEADSET and cap.values["silent"] == 0.0


def test_a_change_inside_thx_reopens():
    win = FakeWindows([VIRTUAL, TV, HEADSET], VIRTUAL, through=HEADSET.id)
    cap = capture(win)
    win.through = TV.id
    with pytest.raises(_DevicesChanged):
        run(cap, win, 1)
    assert capture(win).carrier == TV


@pytest.mark.parametrize("through", ["", "id-unplugged", TV.id])
def test_a_missing_or_stale_thx_setting_falls_back_to_the_device_that_carries_the_sound(through):
    win = FakeWindows([VIRTUAL, TV, HEADSET, SPEAKERS], VIRTUAL, through=through)
    win.plays(VIRTUAL, heard=False)
    win.plays(HEADSET, meter=lambda t: 0.8 * music(t - 0.09))  # later and quieter, as over Bluetooth
    win.plays(SPEAKERS, meter=other)  # something else is playing there
    cap = capture(win)
    run(cap, win, 5)
    assert cap.carrier == HEADSET and cap.values["silent"] == 0.0


def test_only_an_app_meter_moving_still_counts_as_playing():
    win = FakeWindows([VIRTUAL, HEADSET], VIRTUAL)
    win.delivers.add(VIRTUAL.id)
    win.sessions.add(VIRTUAL.id)
    win.plays(HEADSET)
    cap = capture(win)
    run(cap, win, 10)
    assert cap.playing and cap.looking
    assert cap.carrier is None and cap.values["silent"] == 1.0  # its meter never matched


def test_an_unrelated_device_is_never_listened_to():
    """Nothing plays on the selected device, so another device's sound is not its sound."""
    win = FakeWindows([SPEAKERS, TV], SPEAKERS)
    win.plays(TV)
    cap = capture(win)
    run(cap, win, 10)
    assert cap.carrier is None and cap.values["silent"] == 1.0 and not cap.looking


def test_two_unrelated_devices_are_not_guessed_between(capsys):
    win = FakeWindows([VIRTUAL, TV, HEADSET], VIRTUAL)
    win.plays(VIRTUAL, heard=False)
    win.plays(TV, meter=lambda t: 0.3)
    win.plays(HEADSET, meter=lambda t: 0.2)
    cap = capture(win)
    run(cap, win, 10)
    assert cap.carrier is None and cap.looking and cap.values["silent"] == 1.0
    assert capsys.readouterr().err.count("can't be heard") == 1


def test_the_selected_device_wins_again_once_its_own_loopback_carries_sound():
    win = FakeWindows([VIRTUAL, HEADSET], VIRTUAL, through=HEADSET.id)
    win.plays(HEADSET)
    cap = capture(win)
    run(cap, win, 1)
    win.plays(VIRTUAL)
    run(cap, win, 0.2)
    assert cap.carrier is None and win.streams[1].closed


def test_no_silence_is_invented_between_blocks():
    """The old loop fed about one made-up silent block per real one, which wrecked the tempo."""
    win = FakeWindows([SPEAKERS], SPEAKERS)
    win.plays(SPEAKERS)
    cap = capture(win)
    seen = []
    process = cap._analyzer.process
    cap._analyzer.process = lambda block: (seen.append(float(np.abs(block).max())), process(block))
    run(cap, win, 4)
    assert len(seen) == pytest.approx(4 * RATE / HOP, abs=2) and min(seen) > 0


def test_an_idle_loopback_becomes_silence_in_real_time():
    win = FakeWindows([SPEAKERS], SPEAKERS)
    win.plays(SPEAKERS)
    cap = capture(win)
    run(cap, win, 1)
    win.delivers.clear()
    win.meter.clear()
    run(cap, win, 3)
    assert cap.values["silent"] == 1.0 and cap.values["level"] < 0.01
    assert cap._analyzer._t == pytest.approx(4.0, abs=0.2)


def test_the_selection_changing_while_running_is_followed(monkeypatch):
    import time

    monkeypatch.setattr(audio, "CHECK_S", 0.01)
    win = FakeWindows([SPEAKERS, HEADSET], SPEAKERS)
    sig = SystemAudio(backend=win)
    sig.start()
    try:
        def until(check):
            end = time.time() + 5
            while not check() and time.time() < end:
                win.now += 0.02
                time.sleep(0.002)
            assert check()

        until(lambda: sig.device_name == "Realtek Audio")
        win.pick = HEADSET.id
        until(lambda: sig.device_name == "WH-1000XM6")
        assert win.streams[0].closed
        win.pick = "gone"
        until(lambda: sig.status()["state"] == "failed")
        assert "no output device" in sig.status()["error"] and sig.values["silent"] == 1.0
    finally:
        sig.stop()
    assert all(s.closed for s in win.streams) and win.closed >= 2


def test_status_names_both_devices_and_says_what_is_going_on():
    win = FakeWindows([VIRTUAL, HEADSET], VIRTUAL, through=HEADSET.id)
    sig = SystemAudio(backend=win, clock=lambda: win.now)
    assert sig.status() == {"state": "starting", "device": None, "error": None}
    sig._capture = cap = capture(win)
    run(cap, win, 1)
    assert sig.status() == {"state": "silent", "device": "THX Spatial -> WH-1000XM6", "error": None}
    win.plays(HEADSET)
    run(cap, win, 1)
    assert sig.status()["state"] == "hearing"
    win.audible.clear()
    win.sessions.add(VIRTUAL.id)
    run(cap, win, 3)
    assert sig.status()["state"] == "searching"


@pytest.mark.parametrize("name, label", [
    ("Headphones (WH-1000XM6)", "WH-1000XM6"),
    ("Speakers (Realtek(R) Audio)", "Realtek(R) Audio"),
    ("LG TV SSCR2 (NVIDIA High Definition Audio)", "LG TV SSCR2 (NVIDIA High Definition Audio)"),
])
def test_device_labels(name, label):
    assert Endpoint("x", name).label == label
