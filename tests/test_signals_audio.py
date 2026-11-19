"""Audio analysis on synthetic sound, plus app-level and focus signals with faked inputs."""

import sys

import numpy as np
import pytest

from podle.apps import AppGroups, load_apps
from podle.signals.analysis import KEYS, AudioAnalyzer
from podle.signals.app_audio import AppAudio, Envelope
from podle.signals.focus import Focus

SR, HOP = 48000, 1024


def feed(an: AudioAnalyzer, signal: np.ndarray) -> list[dict]:
    out = []
    for i in range(0, signal.size - HOP + 1, HOP):
        out.append(dict(an.process(signal[i : i + HOP])))
    return out


def click_track(bpm: float, seconds: float) -> np.ndarray:
    """Kick-like thumps (decaying 60 Hz burst) on every beat, over quiet noise."""
    n = int(SR * seconds)
    x = np.random.default_rng(0).normal(0, 0.003, n).astype(np.float32)
    kick_len = int(0.12 * SR)
    t = np.arange(kick_len) / SR
    kick = (0.8 * np.sin(2 * np.pi * 60 * t) * np.exp(-t / 0.03)).astype(np.float32)
    step = 60.0 / bpm
    for k in range(int(seconds / step)):
        s = int(k * step * SR)
        x[s : s + kick_len] += kick[: n - s]
    return x


def tone(freq: float, seconds: float) -> np.ndarray:
    t = np.arange(int(SR * seconds)) / SR
    return (0.3 * np.sin(2 * np.pi * freq * t)).astype(np.float32)


@pytest.mark.parametrize("bpm", [95.0, 128.0, 150.0])
def test_tempo_estimate(bpm):
    an = AudioAnalyzer(SR, HOP)
    feed(an, click_track(bpm, 12.0))
    assert an.values["bpm"] == pytest.approx(bpm, rel=0.04)
    assert an.values["bpm_conf"] > 0.3


def test_beats_land_on_kicks():
    bpm = 120.0
    an = AudioAnalyzer(SR, HOP)
    frames = feed(an, click_track(bpm, 10.0))
    dt = HOP / SR
    hits = [i * dt for i, f in enumerate(frames) if f["beat"] > 0.95]
    hits = [h for h in hits if h > 2.0]  # let the adaptive threshold settle
    assert len(hits) >= 12
    # every beat is stamped within one hop of a kick (the block that contains it starts up to a hop early)
    phase = [(h % 0.5) for h in hits]
    assert all(p < 0.06 or p > 0.5 - HOP / SR - 0.002 for p in phase), phase


@pytest.mark.parametrize("freq, band", [(60, "bass"), (800, "mid"), (6000, "treble")])
def test_bands_follow_frequency(freq, band):
    an = AudioAnalyzer(SR, HOP)
    feed(an, tone(freq, 2.0))
    v = an.values
    others = {"bass", "mid", "treble"} - {band}
    assert v[band] > 0.9
    assert all(v[o] < 0.2 for o in others), {k: round(v[k], 3) for k in ("bass", "mid", "treble")}


def test_silence_decays_and_flags():
    an = AudioAnalyzer(SR, HOP)
    feed(an, click_track(120, 3.0))
    feed(an, np.zeros(SR * 2, np.float32))
    assert an.values["silent"] == 1.0
    assert an.values["level"] < 0.01 and an.values["beat"] < 0.01


def test_keys_are_fixed():
    an = AudioAnalyzer(SR, HOP)
    feed(an, click_track(120, 2.0))
    assert set(an.values) == set(KEYS)


def test_analysis_memory_is_stable():
    import tracemalloc

    an = AudioAnalyzer(SR, HOP)
    music = click_track(128, 4.0)
    feed(an, music)
    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        for _ in range(5):
            feed(an, music)
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    growth = sum(s.size_diff for s in after.compare_to(before, "filename"))
    assert growth < 64 * 1024, growth


# --- apps / per-app levels / focus ------------------------------------------

APPS = AppGroups({"spotify": frozenset({"spotify.exe"}), "discord": frozenset({"discord.exe"})})


def test_apps_toml_loads():
    apps = load_apps()
    assert apps.group_of("Spotify.exe") == "spotify"
    assert apps.group_of("notepad.exe") is None


def test_app_audio_only_moves_matching_group():
    sig = AppAudio(APPS)
    for _ in range(30):
        sig.feed({"discord": 0.4}, 1 / 30)
    assert sig.values["app.discord"] > 0.9  # auto-gained up to full
    assert sig.values["app.spotify"] == 0.0
    for _ in range(60):
        sig.feed({}, 1 / 30)
    assert sig.values["app.discord"] < 0.1  # released


def test_envelope_attack_is_faster_than_release():
    e = Envelope(attack_s=0.03, release_s=0.25)
    up = [e.update(1.0, 1 / 30) for _ in range(3)][-1]
    e2 = Envelope(attack_s=0.03, release_s=0.25)
    e2.value, e2.peak = 1.0, 1.0
    down = [e2.update(0.0, 1 / 30) for _ in range(3)][-1]
    assert up > 0.9 and down > 0.5


def test_focus_maps_exe_to_group():
    current = {"exe": "Spotify.exe"}
    sig = Focus(APPS, probe=lambda: current["exe"])
    sig.poll()
    assert sig.values == {"focus.spotify": 1.0, "focus.discord": 0.0}
    current["exe"] = "notepad.exe"
    sig.poll()
    assert sig.values == {"focus.spotify": 0.0, "focus.discord": 0.0}
    assert sig.current == "notepad.exe"


@pytest.mark.skipif(sys.platform != "win32", reason="foreground window probe is Windows-only")
def test_real_foreground_probe_returns_a_name():
    from podle.signals.focus import foreground_exe

    name = foreground_exe()
    assert isinstance(name, str)
