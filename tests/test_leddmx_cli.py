from types import SimpleNamespace

from podle import leddmx_cli
from podle.outputs.leddmx import LedDmxAdvertisement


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
    args = leddmx_cli.build_parser().parse_args(["run", "sakura-frost"])
    assert not args.send
    assert args.exclude == []
    assert args.color_order == "auto"


def test_parser_collects_repeated_excludes():
    args = leddmx_cli.build_parser().parse_args(["run", "sakura-frost", "--exclude", "TL W_G4", "--exclude", "fans"])
    assert args.exclude == ["TL W_G4", "fans"]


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
