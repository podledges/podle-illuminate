import gc
import math
import tracemalloc

import numpy as np
import pytest

from podle.loop import LoopBuffer, fit_to_loop, tempo_loop
from podle.signals.fake_audio import FakeAudio
from podle.themes import build_params, list_themes, load_theme

SNAPSHOT = {"t": 0.0, "dt": 0.0, "beat": 0.5, "bass": 0.4, "mid": 0.5, "treble": 0.5, "level": 0.5}


def test_device_led_counts(devices):
    counts = {d.name: d.led_count for d in devices}
    assert counts == {
        "HS II S1": 24,
        "StrimerW_2": 174,
        "StrimerW_7": 132,
        "TL W_LCDG3": 52,
        "TL W_G4": 78,
        "TL W_LCDG5": 52,
        "TL W_LCDG6": 78,
    }
    assert all(d.per_segment == 26 for d in devices if d.kind == "fans")


def test_fit_to_loop_rounds_to_whole_cycles():
    theme = load_theme("sakura_frost")
    p = fit_to_loop(theme, {"fan_speed": 0.05, "pulse_speed": -0.12, "other": 7}, period=21.6)
    assert p["fan_speed"] * 21.6 == pytest.approx(1)
    assert p["pulse_speed"] * 21.6 == pytest.approx(-3)
    assert p["other"] == 7


def test_tempo_loop():
    frames, interval = tempo_loop(bpm=120, beats=4)  # 2 s
    assert frames * interval == pytest.approx(2.0)
    assert interval >= 0.054 and frames == 37
    frames, interval = tempo_loop(bpm=60, beats=32)  # 32 s: capped at 400 frames
    assert frames == 400 and frames * interval == pytest.approx(32.0)


@pytest.mark.parametrize("name", list_themes())
def test_loop_matches_render_and_is_seamless(name, devices):
    theme = load_theme(name)
    loop = LoopBuffer(devices, frames=400, interval=0.054, quantize_bits=None)  # compare exact render output
    params = fit_to_loop(theme, build_params(theme, devices), loop.period)
    data = loop.render(theme, params, SNAPSHOT)
    for d in devices:
        assert data[d.name].shape == (400, d.led_count, 3) and data[d.name].dtype == np.uint8

    def at(t):
        out = {d.name: np.zeros((d.led_count, 3), np.uint8) for d in devices}
        theme.render(t, SNAPSHOT, params, out)
        return out

    frame_17 = at(17 * loop.interval)
    wrapped = at(loop.period)  # one period later should be frame 0 again
    for d in devices:
        np.testing.assert_array_equal(data[d.name][17], frame_17[d.name])
        np.testing.assert_allclose(data[d.name][0], wrapped[d.name], atol=1)
    assert any(not np.array_equal(data[d.name][0], data[d.name][137]) for d in devices)


def test_tempo_synced_audio_loop(devices):
    theme = load_theme("audio_pulse")
    frames, interval = tempo_loop(bpm=120, beats=4)
    loop = LoopBuffer(devices, frames, interval)
    params = fit_to_loop(theme, build_params(theme, devices), loop.period)
    data = loop.render(theme, params, signals_at=FakeAudio(bpm=120).at)
    pump = data["HS II S1"].reshape(frames, -1).sum(axis=1)
    beat_frames = [math.ceil(b * 0.5 / interval) for b in range(4)]  # first frame at or after each beat
    assert all(pump[i] > pump[i + 8] for i in beat_frames)  # bright on the beat, decays after


def test_loop_render_does_not_grow(devices):
    theme = load_theme("sakura_frost")
    loop = LoopBuffer(devices, frames=400, interval=0.054)
    params = fit_to_loop(theme, build_params(theme, devices), loop.period)
    loop.render(theme, params, SNAPSHOT)
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        for _ in range(5):
            loop.render(theme, params, SNAPSHOT)
        gc.collect()
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    ignore = [tracemalloc.Filter(False, tracemalloc.__file__)]
    growth = sum(s.size_diff for s in after.filter_traces(ignore).compare_to(before.filter_traces(ignore), "lineno"))
    assert growth < 4096
