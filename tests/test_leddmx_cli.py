from types import SimpleNamespace

from podle import leddmx_cli
from podle.config import Device, Profile
from podle.outputs.leddmx import LedDmxAdvertisement
from podle.signals import make_signal


def test_scan_prints_leddmx_devices(monkeypatch, capsys):
    async def found():
        return [LedDmxAdvertisement("LED DMX 00-1234", "AA:BB:CC:DD:EE:FF")]

    monkeypatch.setattr(leddmx_cli, "scan_leddmx", found)
    assert leddmx_cli.cmd_scan(SimpleNamespace()) == 0
    assert capsys.readouterr().out == "LED DMX 00-1234  AA:BB:CC:DD:EE:FF\n"


def test_empty_scan_names_radio_power_and_range(monkeypatch, capsys):
    async def missing():
        return []

    monkeypatch.setattr(leddmx_cli, "scan_leddmx", missing)
    assert leddmx_cli.cmd_scan(SimpleNamespace()) == 1
    output = capsys.readouterr().out
    assert "Bluetooth is switched on" in output
    assert "has power" in output
    assert "in range" in output
    assert "phone app" not in output


def test_parser_defaults_to_dry_run():
    args = leddmx_cli.build_parser().parse_args(["run", "sakura"])
    assert not args.send
    assert args.exclude == []
    assert args.color_order == "auto"


def test_parser_collects_repeated_excludes():
    args = leddmx_cli.build_parser().parse_args(["run", "sakura", "--exclude", "TL W_G4", "--exclude", "fans"])
    assert args.exclude == ["TL W_G4", "fans"]


def stub_hardware(monkeypatch):
    devices = [Device("a", "", "fans", 2, segments=1), Device("b", "", "pump", 1)]
    profile = Profile(
        slug="test-profile",
        name="Test Profile",
        theme="sakura_frost",
        palette={},
        params={},
        signals=[],
        fps=30.0,
    )
    monkeypatch.setattr(leddmx_cli, "load_devices", lambda: devices)
    monkeypatch.setattr(leddmx_cli, "load_profile", lambda slug: profile)


def test_dry_run_averages_only_the_devices_left_after_exclude(monkeypatch, capsys):
    stub_hardware(monkeypatch)
    assert leddmx_cli.main(["run", "test-profile", "--exclude", "b", "--duration", "0"]) == 0
    out = capsys.readouterr().out
    averaging = next(line for line in out.splitlines() if "averaging ->" in line)
    assert averaging.strip() == "averaging -> a"
    assert "dry run" in out
    assert "0 BLE writes" in out


def test_dry_run_averages_every_device_when_nothing_is_excluded(monkeypatch, capsys):
    stub_hardware(monkeypatch)
    assert leddmx_cli.main(["run", "test-profile", "--duration", "0"]) == 0
    averaging = next(line for line in capsys.readouterr().out.splitlines() if "averaging ->" in line)
    assert averaging.strip() == "averaging -> a, b"


def test_run_reacts_to_what_it_is_told_to(monkeypatch):
    stub_hardware(monkeypatch)
    started = []
    monkeypatch.setattr(leddmx_cli, "make_signal", lambda name: started.append(name) or make_signal("clock"))
    for mode in ("off", "music", "voice"):
        started.clear()
        assert leddmx_cli.main(["run", "test-profile", "--react", mode, "--duration", "0"]) == 0
        assert started == {"off": [], "music": ["audio"], "voice": ["voice"]}[mode]


def test_run_rejects_an_exclude_that_matches_no_device(monkeypatch, capsys):
    stub_hardware(monkeypatch)
    assert leddmx_cli.main(["run", "test-profile", "--exclude", "nosuchgroup", "--duration", "0"]) == 1
    assert "match no device" in capsys.readouterr().err


def test_bluetooth_failure_reports_cleanly_instead_of_a_traceback(monkeypatch, capsys):
    class RadioOff(Exception):
        pass

    async def radio_off():
        raise RadioOff("Bluetooth device is turned off")

    monkeypatch.setattr(leddmx_cli, "scan_leddmx", radio_off)
    assert leddmx_cli.main(["scan"]) == 1
    assert capsys.readouterr().err == "error: Bluetooth device is turned off\n"


def test_ctrl_c_during_scan_exits_without_a_traceback(monkeypatch, capsys):
    async def interrupted():
        raise KeyboardInterrupt

    monkeypatch.setattr(leddmx_cli, "scan_leddmx", interrupted)
    assert leddmx_cli.main(["scan"]) == 130
    assert "Traceback" not in capsys.readouterr().err
