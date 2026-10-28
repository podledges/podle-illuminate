import numpy as np
import pytest

from podle.signals.fake_audio import FakeAudio
from podle.themes import build_params, list_themes, load_theme


def frames_for(devices):
    return {d.name: np.zeros((d.led_count, 3), np.uint8) for d in devices}


def render(name, devices, t, signals=None):
    theme = load_theme(name)
    params = build_params(theme, devices)
    out = frames_for(devices)
    theme.render(t, signals if signals is not None else dict(FakeAudio().at(t), t=t, dt=1 / 30), params, out)
    return out


@pytest.mark.parametrize("name", list_themes())
def test_render_is_deterministic(name, devices):
    a = render(name, devices, 12.34)
    render(name, devices, 99.0)  # touch shared scratch buffers in between
    b = render(name, devices, 12.34)
    for dev in a:
        np.testing.assert_array_equal(a[dev], b[dev])


@pytest.mark.parametrize("name", list_themes())
def test_render_animates_and_lights_every_device(name, devices):
    a = render(name, devices, 1.0)
    b = render(name, devices, 1.7)
    assert any(not np.array_equal(a[d], b[d]) for d in a)
    for d, buf in a.items():
        assert buf.max() > 0, f"{name}: {d} is dark"


def test_sakura_frost_spec(devices):
    out = render("sakura_frost", devices, 5.0)
    by = {d.name: d for d in devices}
    # pump: static ice cyan at 50%
    np.testing.assert_allclose(out["HS II S1"], np.tile([46, 112, 115], (24, 1)), atol=1)
    for name, buf in out.items():
        if by[name].kind == "fans":
            assert buf.max() <= 0.6 * 255 + 1  # ~60%
            # between warm white and blush pink: red channel is full scale (×0.6), green varies
            assert np.all(buf[:, 0] >= 152)
            assert np.ptp(buf[:, 1]) > 30
        if by[name].kind == "strimer":
            assert buf.max() <= 0.45 * 255 + 1


def _pulse_pos(buf, dev):
    row0 = buf[: dev.per_segment, 1]  # green dips where the pink pulse is
    return dev.pos[int(np.argmin(row0))]


def test_sakura_strimers_run_opposite_ways(devices):
    by = {d.name: d for d in devices}
    a = render("sakura_frost", devices, 1.0)
    b = render("sakura_frost", devices, 2.0)
    gpu = _pulse_pos(b["StrimerW_2"], by["StrimerW_2"]) - _pulse_pos(a["StrimerW_2"], by["StrimerW_2"])
    atx = _pulse_pos(b["StrimerW_7"], by["StrimerW_7"]) - _pulse_pos(a["StrimerW_7"], by["StrimerW_7"])
    assert gpu > 0 > atx


def test_audio_pulse_follows_beat(devices):
    quiet = render("audio_pulse", devices, 1.0, {"beat": 0.0, "bass": 0.0})
    loud = render("audio_pulse", devices, 1.0, {"beat": 1.0, "bass": 1.0})
    for d in quiet:
        assert int(loud[d].sum()) > 3 * int(quiet[d].sum())
    # bass pushes colour from cool blue toward hot pink: red up, blue down
    q, l = quiet["HS II S1"].astype(int), loud["HS II S1"].astype(int)
    assert (l[:, 0] / l.sum(1)).mean() > (q[:, 0] / q.sum(1)).mean()
