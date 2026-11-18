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


def test_pink_nebula_runs_on_clock_alone(devices):
    out = render("pink_nebula", devices, 3.0, signals={})  # no audio keys at all
    assert all(buf.max() > 0 for buf in out.values())


def test_pink_nebula_stays_dim_and_pink(devices):
    by = {d.name: d for d in devices}
    defaults = load_theme("pink_nebula").DEFAULTS
    caps = {
        "fans": defaults["fan_brightness"],
        "strimer": defaults["strimer_brightness"],
        "pump": defaults["pump_brightness"],
    }
    # The Pink Atmosphere lamp script breathes between 6% and 30%: mood lighting, not task
    # lighting. The case may sit a sliver above the lamps' ceiling, nowhere near a third brighter.
    assert all(0.06 <= c <= 0.33 for c in caps.values()), caps
    for t in (0.0, 3.6, 7.2, 11.0, 20.0, 60.0, 333.3):
        out = render("pink_nebula", devices, t, signals={})
        for name, buf in out.items():
            assert buf.max() <= caps[by[name].kind] * 255 + 1, f"{name} too bright at t={t}"
            # dark saturated pink around hs(330, 95): red leads, blue follows, green stays low
            tot = buf.astype(int).sum(axis=0)
            assert tot[0] > tot[2] > tot[1], f"{name} off-palette at t={t}: {tot}"


def test_pink_nebula_does_not_repeat_within_ten_minutes(devices):
    theme = load_theme("pink_nebula")
    params = build_params(theme, devices)
    out = frames_for(devices)
    samples = []
    for i in range(600):  # one sample per second for ten minutes
        theme.render(float(i), {}, params, out)
        samples.append(np.concatenate([buf.mean(axis=0) for buf in out.values()]))
    arr = np.stack(samples)
    for lag in range(1, 300):  # no lag up to five minutes brings the pattern back
        diff = np.abs(arr[lag:] - arr[:-lag]).max()
        assert diff > 2.0, f"pattern repeats at a lag of {lag}s (max diff {diff:.2f})"


def test_pink_nebula_sparkles_come_and_go(devices):
    theme = load_theme("pink_nebula")
    params = build_params(theme, devices)
    out = frames_for(devices)
    total = sum(d.led_count for d in devices)
    counts = []
    for i in range(240):  # two minutes at 2 Hz
        theme.render(i * 0.5, {}, params, out)
        # a sparkle pulls green up toward the warm star colour; the base pink keeps green far below blue
        counts.append(sum(
            int(np.count_nonzero((buf[:, 1].astype(int) > 0.6 * buf[:, 2].astype(int)) & (buf[:, 1] > 8)))
            for buf in out.values()
        ))
    assert max(counts) > 0, "no sparkle ever appeared"
    assert max(counts) < 0.15 * total, "sparkles are not sparing"
    assert min(counts) < max(counts), "sparkles never fade"


def test_audio_pulse_follows_beat(devices):
    quiet = render("audio_pulse", devices, 1.0, {"beat": 0.0, "bass": 0.0})
    loud = render("audio_pulse", devices, 1.0, {"beat": 1.0, "bass": 1.0})
    for d in quiet:
        assert int(loud[d].sum()) > 3 * int(quiet[d].sum())
    # bass pushes colour from cool blue toward hot pink: red up, blue down
    q, l = quiet["HS II S1"].astype(int), loud["HS II S1"].astype(int)
    assert (l[:, 0] / l.sum(1)).mean() > (q[:, 0] / q.sum(1)).mean()
