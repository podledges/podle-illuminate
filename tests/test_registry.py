"""`registry.load` against L-Connect's `savedDevices.config`, in the shapes .NET writes it.

The file is someone else's serialized output: its lists arrive either bare or wrapped in
`{"$values": [...]}`, and a shape we refuse to read takes `illuminate serve` and every Refresh
down with it.
"""

import json

import pytest

from podle.wireless import registry

# The rear group as the 2026-12-14 inventory records it (`data/fan-inventory-2026-12-14/report.md`):
# two fans on master d6:13:7e:72:ab:3c, channel 8, 52 LEDs, a screen on the first fan only.
REAR = {
    "MacStr": "C5:94:53:62:32:E1",
    "MasterMacStr": "D6:13:7E:72:AB:3C",
    "channel": 8,
    "rx_type": 5,
    "LedNum": 52,
    "GroupName": "TL W_G1",
    "bind_to_master": True,
    "BindStatus": 1,
    "fan_num": 2,
    "BindLcd": [True, False],
}


def write(path, body):
    path.write_text(json.dumps(body), encoding="utf-8-sig")
    return path


def test_a_bare_list_and_a_dotnet_values_wrapper_read_the_same(tmp_path):
    bare = registry.load(write(tmp_path / "bare.config", [REAR]))
    wrapped = registry.load(write(tmp_path / "wrapped.config", {
        "$values": [{**REAR, "BindLcd": {"$values": [True, False]}}],
    }))
    assert bare == wrapped
    rear = bare["c5:94:53:62:32:e1"]
    assert rear.master_mac == "d6:13:7e:72:ab:3c" and rear.channel == 8 and rear.rx_type == 5
    assert rear.led_num == 52 and rear.bound
    assert rear.fans == 2 and rear.lcd == (True, False)


def test_the_fan_count_comes_from_the_screen_flags_when_the_file_omits_it(tmp_path):
    """Without this the group reports no screens at all, and swapping a plain fan for one with a
    screen - the one hardware change expected - shows up nowhere."""
    no_count = {k: v for k, v in REAR.items() if k != "fan_num"}
    # The side group, as the same inventory records it: two fans, a screen on both.
    zero = {**REAR, "MacStr": "32:D6:EE:72:AB:3C", "fan_num": 0, "BindLcd": [True, True]}
    reg = registry.load(write(tmp_path / "devices.config", [no_count, zero]))
    assert reg["c5:94:53:62:32:e1"].fans == 2
    assert reg["c5:94:53:62:32:e1"].lcd == (True, False)
    assert reg["32:d6:ee:72:ab:3c"].fans == 2 and reg["32:d6:ee:72:ab:3c"].lcd == (True, True)


def test_a_device_with_no_fans_has_no_screen_flags(tmp_path):
    strimer = {**REAR, "MacStr": "4C:48:EF:72:AB:E1", "LedNum": 174, "fan_num": 0, "BindLcd": []}
    reg = registry.load(write(tmp_path / "devices.config", [strimer]))
    assert reg["4c:48:ef:72:ab:e1"].fans == 0 and reg["4c:48:ef:72:ab:e1"].lcd == ()


def test_a_device_not_bound_to_its_master_is_reported_unbound(tmp_path):
    reg = registry.load(write(tmp_path / "devices.config", [{**REAR, "BindStatus": 0}]))
    assert not reg["c5:94:53:62:32:e1"].bound


def test_a_strimer_or_pump_has_no_fans_even_though_l_connect_pads_its_per_fan_arrays(tmp_path):
    """L-Connect writes four `BindLcd` entries on every row; read naively, a Strimer had four fans."""
    strimer = {**REAR, "MacStr": "4C:48:EF:72:AB:E1", "LedNum": 174, "fan_num": 0, "dev_type": 3,
               "RecType": [1, 0, 0, 0], "BindLcd": [False] * 4}
    pump = {**strimer, "MacStr": "12:0E:E4:E5:66:E1", "LedNum": 24, "dev_type": 11, "RecType": [11, 0, 0, 0]}
    fans = {**REAR, "fan_num": 0, "dev_type": 0, "RecType": [28, 28, 0, 0], "BindLcd": [True, False, False, False]}
    reg = registry.load(write(tmp_path / "devices.config", [strimer, pump, fans]))
    assert reg["4c:48:ef:72:ab:e1"].fans == 0 and reg["4c:48:ef:72:ab:e1"].lcd == ()
    assert reg["12:0e:e4:e5:66:e1"].fans == 0
    assert reg["c5:94:53:62:32:e1"].fans == 2 and reg["c5:94:53:62:32:e1"].lcd == (True, False)


def test_a_malformed_row_is_refused_with_where_it_is(tmp_path):

    broken = {k: v for k, v in REAR.items() if k != "rx_type"}
    with pytest.raises(ValueError, match="has no rx_type"):
        registry.load(write(tmp_path / "devices.config", [broken]))


def test_a_missing_registry_says_what_removed_it_and_both_ways_back(tmp_path):
    """L-Connect deletes savedDevices.config whenever its "Lock bound devices" option goes off, which
    it can do on its own; a bare 'No such file' then left every run dead with no way forward."""
    import pytest

    path = tmp_path / "slv3/config/savedDevices.config"
    with pytest.raises(FileNotFoundError) as caught:
        registry.load(path)
    message = str(caught.value)
    assert str(path) in message
    assert "Lock bound devices" in message
    assert "illuminate inventory import" in message and "--registry snapshot" in message
