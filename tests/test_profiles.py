import numpy as np
import pytest

from podle.config import hex_to_rgb, list_profiles, load_profile
from podle.signals import SIGNALS
from podle.themes import build_params, list_themes, load_theme

EXPECTED_DEVICES = {
    "HS II S1": "12:0e:e4:e5:66:e1",
    "StrimerW_2": "4c:48:ef:72:ab:e1",
    "StrimerW_7": "81:fc:13:50:6c:e1",
    "TL W_LCDG3": "c5:94:53:62:32:e1",
    "TL W_G4": "c2:a7:d8:e5:66:e1",
    "TL W_LCDG5": "b1:10:dc:62:32:e1",
    "TL W_LCDG6": "32:d6:ee:72:ab:3c",
}


def test_device_map(devices):
    assert {d.name: d.mac for d in devices} == EXPECTED_DEVICES
    fans = {d.name: d.segments for d in devices if d.kind == "fans"}
    assert fans == {"TL W_LCDG3": 2, "TL W_G4": 3, "TL W_LCDG5": 2, "TL W_LCDG6": 3}
    roles = {d.role for d in devices if d.kind == "strimer"}
    assert roles == {"gpu", "atx"}
    for d in devices:
        assert d.pos.shape == d.seg.shape == (d.led_count,)
        assert 0.0 <= d.pos.min() and d.pos.max() <= 1.0


def test_shipped_profiles_exist():
    assert {"sakura-frost", "glacier-aurora", "audio-pulse"} <= set(list_profiles())


@pytest.mark.parametrize("slug", list_profiles())
def test_profile_loads(slug, devices):
    p = load_profile(slug)
    assert p.theme in list_themes()
    assert p.fps > 0
    assert all(s in SIGNALS for s in p.signals)
    for rgb in p.palette.values():
        assert rgb.shape == (3,) and rgb.dtype == np.float32
    theme = load_theme(p.theme)
    params = build_params(theme, devices, p.palette, p.params)
    # every profile param overrides something the theme knows about (catches typos)
    assert set(p.params) <= set(theme.DEFAULTS)
    assert set(theme.PALETTE) <= set(params["palette"])


def test_sakura_palette_matches_reference():
    p = load_profile("sakura-frost")
    assert p.palette["white"].tolist() == [0xFF, 0xF1, 0xE6]
    assert p.palette["pink"].tolist() == [0xFF, 0x9E, 0xD8]
    assert p.palette["cyan"].tolist() == [0x5C, 0xE1, 0xE6]


def test_bad_inputs(tmp_path):
    with pytest.raises(ValueError):
        hex_to_rgb("#12345")
    with pytest.raises(FileNotFoundError):
        load_profile("no-such-profile")
    bad = tmp_path / "bad.toml"
    bad.write_text('name = "x"\n')
    with pytest.raises(ValueError, match="theme"):
        load_profile(bad)
    with pytest.raises(ValueError):
        load_theme("os")
