from types import SimpleNamespace

from podle import leddmx_cli
from podle.outputs.leddmx import LedDmxAdvertisement


def test_scan_prints_leddmx_devices(monkeypatch, capsys):
    async def found(timeout):
        return [LedDmxAdvertisement("LED DMX 00-1234", "AA:BB:CC:DD:EE:FF")]

    monkeypatch.setattr(leddmx_cli, "scan_leddmx", found)
    assert leddmx_cli.cmd_scan(SimpleNamespace(timeout=0.1)) == 0
    assert capsys.readouterr().out == "LED DMX 00-1234  AA:BB:CC:DD:EE:FF\n"


def test_scan_reports_phone_connection_without_disconnecting(monkeypatch, capsys):
    async def missing(timeout):
        return []

    monkeypatch.setattr(leddmx_cli, "scan_leddmx", missing)
    assert leddmx_cli.cmd_scan(SimpleNamespace(timeout=0.1)) == 1
    output = capsys.readouterr().out
    assert "phone app may already hold" in output
    assert "did not disconnect" in output


def test_parser_defaults_to_dry_run():
    args = leddmx_cli.build_parser().parse_args(["run", "sakura-frost"])
    assert not args.send
    assert args.name == "LED DMX"
    assert args.color_order == "auto"
