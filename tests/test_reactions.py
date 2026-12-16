"""Reactions layered on themes: correctness, targeting, and no allocation in the hot path."""

import gc
import tracemalloc

import numpy as np
import pytest

from podle.config import load_profile
from podle.reactions import compose, list_reactions, make_reaction


def frames_for(devices, value=200):
    return {d.name: np.full((d.led_count, 3), value, np.uint8) for d in devices}


def test_builtin_reactions_listed():
    assert {"intensity", "pulse"} <= set(list_reactions())


def test_intensity_scales_brightness_keeps_colour(devices):
    r = make_reaction({"type": "intensity", "source": "level", "floor": 0.25, "ceiling": 1.0}, devices)
    f = {d.name: np.tile(np.array([200, 100, 50], np.uint8), (d.led_count, 1)) for d in devices}
    r.apply(0.0, {"level": 0.0}, f)
    px = f[devices[0].name][0].astype(int)
    assert px.tolist() == [50, 25, 12]  # 25 % brightness, same hue
    f = {d.name: np.tile(np.array([200, 100, 50], np.uint8), (d.led_count, 1)) for d in devices}
    r.apply(0.1, {"level": 1.0}, f)
    assert f[devices[0].name][0].tolist() == [200, 100, 50]


def test_targets_limit_devices(devices):
    r = make_reaction({"type": "intensity", "source": "level", "floor": 0.0, "targets": ["pump"]}, devices)
    f = frames_for(devices)
    r.apply(0.0, {"level": 0.0}, f)
    for d in devices:
        expected = 0 if d.kind == "pump" else 200
        assert (f[d.name] == expected).all(), d.name


def test_pulse_pulls_toward_colour_on_beat(devices):
    r = make_reaction({"type": "pulse", "color": "#FF0000", "amount": 1.0, "sharpness": 1.0}, devices)
    f = frames_for(devices, 0)
    r.apply(0.0, {"beat": 0.0}, f)
    assert (f[devices[0].name] == 0).all()
    r.apply(0.1, {"beat": 1.0}, f)
    assert f[devices[0].name][0].tolist() == [255, 0, 0]


@pytest.mark.parametrize("cfg", [
    {"type": "intensity", "source": "level", "floor": 0.0},
    {"type": "pulse", "color": "#FF0000", "amount": 1.0, "sharpness": 1.0},
])
def test_reaction_skips_a_device_missing_from_the_frame_set(devices, cfg):
    """A wireless loop only holds the devices L-Connect has bound; the rest are simply not in it."""
    r = make_reaction(cfg, devices)
    bound = [d for d in devices if d.name != "bottom fans"]
    f = frames_for(bound, 0 if cfg["type"] == "pulse" else 200)
    r.apply(0.0, {"level": 0.0, "beat": 1.0}, f)
    assert "bottom fans" not in f
    expected = [255, 0, 0] if cfg["type"] == "pulse" else [0, 0, 0]
    assert all(f[d.name][0].tolist() == expected for d in bound), "every device it does hold still reacts"


def test_smoothing_softens_jumps(devices):
    r = make_reaction({"type": "intensity", "source": "level", "smooth": 0.2}, devices)
    r.value(0.0, {"level": 0.0})
    assert 0.0 < r.value(0.033, {"level": 1.0}) < 0.3


@pytest.mark.parametrize("bad", [
    {"type": "nope"},
    {"type": "intensity", "flor": 0.2},
    {"type": "intensity", "targets": ["toaster"]},
])
def test_bad_config_is_rejected(devices, bad):
    with pytest.raises(ValueError):
        make_reaction(bad, devices)


@pytest.mark.parametrize("name", ["sakura-music", "voice-calm"])
def test_shipped_profiles_build(devices, name):
    prof = load_profile(name)
    rs = [make_reaction(r, devices) for r in prof.reactions]
    assert rs


def test_composed_render_does_not_allocate(devices):
    rs = [
        make_reaction({"type": "intensity", "source": "level", "smooth": 0.1}, devices),
        make_reaction({"type": "pulse", "targets": ["strimer"]}, devices),
    ]
    render = compose(lambda t, s, p, out: None, rs)
    f = frames_for(devices)
    sig = {"level": 0.5, "beat": 0.7}
    for i in range(50):
        render(i / 30, sig, {}, f)
    gc.collect()
    tracemalloc.start()
    try:
        for i in range(200):  # let numpy/tracemalloc one-time caches settle while tracing
            render(i / 30, sig, {}, f)
        before = tracemalloc.take_snapshot()
        for i in range(4000):
            render(i / 30, sig, {}, f)
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    flt = [tracemalloc.Filter(False, tracemalloc.__file__)]
    growth = sum(s.size_diff for s in after.filter_traces(flt).compare_to(before.filter_traces(flt), "filename"))
    assert growth < 2048, growth
