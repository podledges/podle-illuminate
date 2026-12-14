import json
import tomllib
from pathlib import Path

import numpy as np
import pytest

from podle.config import (
    PaletteRewriteError,
    fan_id,
    hex_to_rgb,
    list_profiles,
    load_devices,
    load_profile,
    rgb_to_hex,
    save_profile_palette,
    update_palette_text,
)
from podle.signals import SIGNALS
from podle.themes import build_params, list_themes, load_theme

EXPECTED_DEVICES = {
    "rear fans": "c5:94:53:62:32:e1",
    "side fans": "32:d6:ee:72:ab:3c",
    "GPU strimer": "4c:48:ef:72:ab:e1",
    "bottom fans": "c2:a7:d8:e5:66:e1",
    "24-pin strimer": "81:fc:13:50:6c:e1",
    "HS II S1": "12:0e:e4:e5:66:e1",
}


def test_device_map(devices):
    assert {d.name: d.mac for d in devices} == EXPECTED_DEVICES
    fans = {d.name: d.segments for d in devices if d.kind == "fans"}
    assert fans == {"rear fans": 2, "side fans": 2, "bottom fans": 3}
    # Seven fans, at the three positions they are asked for by.
    assert sum(fans.values()) == 7
    assert {d.position for d in devices if d.kind == "fans"} == {"rear", "side", "bottom"}
    roles = {d.role for d in devices if d.kind == "strimer"}
    assert roles == {"gpu", "atx"}
    for d in devices:
        assert d.pos.shape == d.seg.shape == (d.led_count,)
        assert 0.0 <= d.pos.min() and d.pos.max() <= 1.0


def test_every_fan_has_its_own_label_and_slice(devices):
    fans = [d for d in devices if d.kind == "fans"]
    assert [d.fan_labels() for d in fans] == [
        ["rear LCD", "rear plain"],
        ["side 1", "side 2"],
        ["bottom 1", "bottom 2", "bottom 3"],
    ]
    ids = [fan_id(label) for d in fans for label in d.fan_labels()]
    assert ids == ["rear-lcd", "rear-plain", "side-1", "side-2", "bottom-1", "bottom-2", "bottom-3"]
    for d in fans:  # the slices tile the device exactly once, in segment order
        covered = [i for seg in range(d.segments) for i in range(d.led_count)[d.fan_slice(seg)]]
        assert covered == list(range(d.led_count))
        with pytest.raises(ValueError):
            d.fan_slice(d.segments)
    assert all(not d.fan_labels() for d in devices if d.kind != "fans")


def write_devices(path, **entry):
    device = {"name": "x", "mac": "aa", "kind": "fans", "led_count": 52, "segments": 2,
              "position": "rear", "fans": ["one", "two"], **entry}
    body = "[[device]]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in device.items() if v is not None) + "\n"
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.parametrize("entry, message", [
    ({"fans": ["only one"]}, "fan labels"),
    ({"kind": "strimer", "position": None, "fans": ["a", "b"]}, "fan labels"),
])
def test_bad_fan_labels_are_refused(entry, message, tmp_path):
    with pytest.raises(ValueError, match=message):
        load_devices(write_devices(tmp_path / "devices.toml", **entry))


@pytest.mark.parametrize("position", [None, "", "top", "Rear"])
def test_a_fan_group_must_sit_at_a_position_the_case_drawing_has(position, tmp_path):
    """The site draws rear, side and bottom and nothing else, so a fourth position cannot be
    accepted here only to break the page that has to place it."""
    path = write_devices(tmp_path / "devices.toml", position=position)
    with pytest.raises(ValueError) as refused:
        load_devices(path)
    said = str(refused.value)
    assert str(path) in said and "'x'" in said and "rear, side, bottom" in said


def test_a_fan_group_must_name_every_one_of_its_fans(tmp_path):
    path = write_devices(tmp_path / "devices.toml", fans=[])
    with pytest.raises(ValueError, match="must name every one of its fans"):
        load_devices(path)
    # The devices that are not fans carry neither field and stay valid.
    other = tmp_path / "other.toml"
    other.write_text('[[device]]\nname = "p"\nkind = "pump"\nled_count = 24\n', encoding="utf-8")
    assert [d.fan_labels() for d in load_devices(other)] == [[]]


def test_two_fans_may_not_share_an_id(tmp_path):
    path = write_devices(tmp_path / "devices.toml", fans=["Rear LCD", "rear lcd"])
    with pytest.raises(ValueError, match="share an id"):
        load_devices(path)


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


# --- palette rewriter ------------------------------------------------------------

SAMPLE = (
    '# Sakura Frost: the reference look.\n'
    'name = "Sakura Frost"\n'
    'theme = "sakura_frost"\n'
    'signals = ["clock"]\n'
    'fps = 30\n'
    '\n'
    '[palette]\n'
    'white = "#FFF1E6"   # warm white\n'
    "pink = '#FF9ED8'    # blush pink\n"
    'cyan = "#5CE1E6"    # ice cyan\n'
    'ice-blue = "#4FC3F7"\n'
    '\n'
    '[params]\n'
    'fan_brightness = 0.6\n'
)


def test_rgb_to_hex_round_trips_with_hex_to_rgb():
    for value in ("#FFF1E6", "#000000", "#5CE1E6"):
        assert rgb_to_hex(hex_to_rgb(value)) == value


def test_update_palette_text_rewrites_only_named_colours_and_keeps_everything_else():
    out = update_palette_text(SAMPLE, {"cyan": "#112233"})
    data = tomllib.loads(out)
    assert data["palette"] == {
        "white": "#FFF1E6", "pink": "#FF9ED8", "cyan": "#112233", "ice-blue": "#4FC3F7",
    }
    assert data["params"]["fan_brightness"] == 0.6
    assert "# warm white" in out and "# blush pink" in out  # comments on untouched lines survive
    assert "pink = '#FF9ED8'" in out  # the quote style of an untouched line is untouched too


def test_update_palette_text_refuses_a_value_in_any_other_toml_form():
    for bad_palette in (
        '[palette]\nwhite = { r = 255, g = 241, b = 230 }\n',  # inline table
        '[palette]\nwhite = ["#FFF1E6"]\n',  # array
        'palette.white = "#FFF1E6"\n',  # dotted key, no [palette] table
        '[palette]\nwhite = """#FFF1E6"""\n',  # multi-line basic string
    ):
        text = f'name = "x"\ntheme = "sakura_frost"\n{bad_palette}'
        with pytest.raises(PaletteRewriteError):
            update_palette_text(text, {"white": "#000000"})


# The writer honours the same one #RRGGBB contract `_HEX` holds the reader to, so no spelling the
# loader would reject can be persisted, and no malformed value can land on a working profile.
@pytest.mark.parametrize("value", ["FFF1E6", "not a colour", " #FFF1E6 ", "#FFF1E", ""])
def test_save_refuses_a_value_that_is_not_the_documented_form(value, tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    path = tmp_path / "sakura-frost.toml"
    path.write_text(SAMPLE, encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(PaletteRewriteError, match="cyan"):
        save_profile_palette("sakura-frost", {"cyan": value})

    assert path.read_bytes() == before  # the working profile is never overwritten with a bad value
    assert tomllib.loads(path.read_text(encoding="utf-8"))["palette"]["cyan"] == "#5CE1E6"
    assert list(tmp_path.glob(".*")) == []


def test_update_palette_text_refuses_a_colour_not_in_the_file():
    with pytest.raises(PaletteRewriteError, match="gold") as refusal:
        update_palette_text(SAMPLE, {"cyan": "#000000", "gold": "#FFD700"})
    assert "bare key" in str(refusal.value)  # the refusal names the edit that makes Save work


# TOML's bare-key grammar is `[A-Za-z0-9_-]+`, and load_profile accepts every one of these,
# so Save has to be able to rewrite them all rather than refusing a profile it happily renders.
@pytest.mark.parametrize("key", ["ice_blue", "ice-blue", "2cool", "-x", "ICE", "a-b_c-9"])
def test_update_palette_text_rewrites_every_toml_bare_key(key):
    text = f'theme = "sakura_frost"\n\n[palette]\n{key} = "#4FC3F7"   # a comment\n'
    assert tomllib.loads(text)["palette"] == {key: "#4FC3F7"}  # the loader's view, independently

    out = update_palette_text(text, {key: "#112233"})

    assert tomllib.loads(out)["palette"] == {key: "#112233"}
    assert "# a comment" in out


def test_update_palette_text_refuses_a_quoted_key_without_advising_invalid_toml():
    """A quoted key is loadable but outside the rewriter's contract; the refusal must stay honest."""
    text = 'theme = "sakura_frost"\n\n[palette]\n"ice blue" = "#4FC3F7"\n'
    assert tomllib.loads(text)["palette"] == {"ice blue": "#4FC3F7"}

    with pytest.raises(PaletteRewriteError, match="ice blue") as refusal:
        update_palette_text(text, {"ice blue": "#112233"})

    assert 'ice blue = "#RRGGBB"' not in str(refusal.value)  # that line would not even parse as TOML
    assert "bare key" in str(refusal.value)


def test_update_palette_text_with_no_colours_is_a_no_op_even_without_a_palette_table():
    text = 'name = "x"\ntheme = "voice_calm"\nsignals = ["clock"]\n'
    assert update_palette_text(text, {}) == text


def test_update_palette_text_refuses_invalid_toml():
    with pytest.raises(PaletteRewriteError):
        update_palette_text("not [ valid toml", {"white": "#000000"})


def test_save_profile_palette_round_trips_through_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    (tmp_path / "sakura-frost.toml").write_text(SAMPLE, encoding="utf-8")

    save_profile_palette("sakura-frost", {"cyan": "#112233", "ice-blue": "#0A0B0C"})

    text = (tmp_path / "sakura-frost.toml").read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["palette"]["cyan"] == "#112233"
    assert data["palette"]["ice-blue"] == "#0A0B0C"
    assert data["palette"]["white"] == "#FFF1E6"
    assert data["params"]["fan_brightness"] == 0.6
    assert "# warm white" in text
    assert b"\r" not in (tmp_path / "sakura-frost.toml").read_bytes()  # an LF file stays LF
    assert list(tmp_path.glob(".*")) == []  # the atomic-write temp file is cleaned up


def test_save_profile_palette_writes_lf_even_when_the_file_was_crlf(tmp_path, monkeypatch):
    """Committed profiles are LF. A Windows save must not leave CRLF and rewrite every line."""
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    path = tmp_path / "windows.toml"
    path.write_bytes(SAMPLE.replace("\n", "\r\n").encode("utf-8"))

    save_profile_palette("windows", {"cyan": "#112233"})

    raw = path.read_bytes()
    assert b"\r" not in raw
    assert raw.count(b"\n") == SAMPLE.count("\n")
    assert tomllib.loads(raw.decode("utf-8"))["palette"]["cyan"] == "#112233"


def test_save_profile_palette_does_not_add_a_newline_the_file_never_had(tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    path = tmp_path / "tail.toml"
    path.write_bytes(b'theme = "sakura_frost"\n[palette]\ncyan = "#5CE1E6"')  # no trailing newline

    save_profile_palette("tail", {"cyan": "#112233"})

    assert path.read_bytes() == b'theme = "sakura_frost"\n[palette]\ncyan = "#112233"'


def test_save_profile_palette_leaves_the_file_untouched_when_it_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    path = tmp_path / "odd.toml"
    path.write_text('name = "x"\ntheme = "sakura_frost"\n[palette]\nwhite = ["#FFF1E6"]\n', encoding="utf-8")
    before = path.read_bytes()

    with pytest.raises(PaletteRewriteError):
        save_profile_palette("odd", {"white": "#000000"})

    assert path.read_bytes() == before
    assert list(tmp_path.glob(".*")) == []


def test_save_profile_palette_leaves_no_temp_file_behind_when_the_write_fails(tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    path = tmp_path / "sakura-frost.toml"
    path.write_text(SAMPLE, encoding="utf-8")
    before = path.read_bytes()
    write_bytes = Path.write_bytes

    def full_disk(self, data):
        if self.name.startswith("."):  # the atomic-write temp file: half lands, then the disk fills up
            write_bytes(self, data[: len(data) // 2])
            raise OSError(28, "No space left on device")
        return write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", full_disk)
    with pytest.raises(OSError):
        save_profile_palette("sakura-frost", {"cyan": "#112233"})

    assert path.read_bytes() == before
    assert list(tmp_path.glob(".*")) == []


# docs/control-site.md:21-24 states one colour contract - a quoted "#RRGGBB" value - and the loader
# has to hold the same line, or the site offers an editable swatch whose Save can only ever fail.
@pytest.mark.parametrize("value", ['"FFF1E6"', '" #FFF1E6 "'])
def test_a_palette_value_the_rewriter_cannot_save_does_not_load_either(value, tmp_path):
    text = f'theme = "sakura_frost"\n\n[palette]\nwhite = {value}\n'
    path = tmp_path / "odd.toml"
    path.write_text(text, encoding="utf-8")
    assert tomllib.loads(text)["palette"]  # valid TOML: the colour contract is what rejects it

    with pytest.raises(PaletteRewriteError):
        update_palette_text(text, {"white": "#000000"})
    with pytest.raises(ValueError, match="white"):
        load_profile(path)


# docs/control-site.md:25-29: a spelling TOML resolves to "#RRGGBB" but writes differently loads and
# renders, and only Save refuses - the loader sees parsed values, never the source line.
@pytest.mark.parametrize("value", ['"""#FFF1E6"""', "'''#FFF1E6'''", '"\\u0023FFF1E6"'])
def test_a_colour_spelling_the_rewriter_cannot_write_still_loads_and_renders(value, tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    path = tmp_path / "odd.toml"
    path.write_text(
        f'theme = "sakura_frost"\n\n[palette]\nwhite = {value}\npink = "#FF9ED8"\n', encoding="utf-8"
    )
    before = path.read_bytes()

    assert load_profile(path).palette["white"].tolist() == [0xFF, 0xF1, 0xE6]  # editable swatch, Save on

    with pytest.raises(PaletteRewriteError, match="white") as refusal:
        save_profile_palette("odd", {"white": "#112233", "pink": "#FF9ED8"})

    assert "pink" not in str(refusal.value)  # the refusal names the one line to rewrite, not all of them
    assert "bare key" in str(refusal.value)
    assert path.read_bytes() == before


def test_the_documented_colour_form_both_loads_and_saves(tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    path = tmp_path / "ok.toml"
    path.write_text('theme = "sakura_frost"\n\n[palette]\nwhite = "#FFF1E6"\n', encoding="utf-8")
    assert load_profile(path).palette["white"].tolist() == [0xFF, 0xF1, 0xE6]

    save_profile_palette("ok", {"white": "#0A0B0C"})

    assert load_profile(path).palette["white"].tolist() == [0x0A, 0x0B, 0x0C]


@pytest.mark.parametrize("value", ["FFF1E6", " #FFF1E6 ", "#FFF1E6\n", "#fff1e", "", None, 5])
def test_hex_to_rgb_takes_only_the_documented_form(value):
    with pytest.raises(ValueError):
        hex_to_rgb(value)


def test_save_profile_palette_with_no_colours_does_not_touch_the_file(tmp_path, monkeypatch):
    """A profile with no [palette] (voice-calm) has nothing to write, so the file is left alone."""
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    path = tmp_path / "voice-calm.toml"
    path.write_text('name = "x"\ntheme = "voice_calm"\nsignals = ["clock"]\n', encoding="utf-8")
    before = path.stat()

    save_profile_palette("voice-calm", {})

    after = path.stat()
    assert after.st_ino == before.st_ino  # os.replace swaps the inode; nothing should have replaced it
    assert after.st_mtime_ns == before.st_mtime_ns
    assert list(tmp_path.glob(".*")) == []


def test_save_profile_palette_requires_an_existing_file(tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    with pytest.raises(FileNotFoundError):
        save_profile_palette("no-such-profile", {"white": "#000000"})
