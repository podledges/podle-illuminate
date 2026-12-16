"""`illuminate doctor` against the 2026-12-15 fixture, with every Windows probe faked. Nothing opens a device."""

import shutil
from pathlib import Path

import pytest

from podle import doctor
from podle.wireless import inventory

FIXTURE = Path(__file__).parent / "fixtures" / "lconnect-2026-12-15"


@pytest.fixture
def probes(tmp_path):
    root = tmp_path / "lconnect"
    shutil.copytree(FIXTURE, root)
    dlls = tmp_path / "dlls"
    dlls.mkdir()
    (dlls / "yuz.dll").write_bytes(b"MZ")
    (dlls / "libusb-1.0.dll").write_bytes(b"MZ")
    return doctor.Probes(
        lconnect_data=root,
        snapshot=tmp_path / "state" / "inventory.json",
        yuz_dll=dlls / "yuz.dll",
        libusb_dll=dlls / "libusb-1.0.dll",
        windows=True,
        processes=lambda: ["L-Connect-Service"],
        services=lambda: {"LConnectService": "RUNNING", "LConnectServiceWatcher": "RUNNING"},
    )


def texts(findings, topic=None, level=None):
    return [f.text for f in findings if (topic is None or f.topic == topic) and (level is None or f.level == level)]


def test_a_healthy_pc_reports_no_failure(probes, devices):
    findings = doctor.run(probes, devices)
    assert doctor.exit_code(findings) == 0, doctor.render(findings)
    assert "6 of 6 devices bound on master d6:13:7e:72:ab:3c channel 8" in texts(findings, "registry")
    assert texts(findings, "devices") == ["devices.toml matches L-Connect's registry (6 devices)"]


def test_doctor_reproduces_the_fan_slot_discrepancy(probes, devices):
    warn = texts(doctor.run(probes, devices), "slots", doctor.WARN)
    assert warn == [
        "fan groups rear fans, side fans, bottom fans have no agreed slot "
        "(saved order 2/3/5; salveIndex 0/0/5; SortIndex 2/3/6; BindingSet order 2/3/6): "
        "fan speed stays with L-Connect"
    ]


def test_doctor_reports_the_bottom_fans_max_speed(probes, devices):
    limits = texts(doctor.run(probes, devices), "limits")
    assert "bottom fans (3 fans reverse): L-Connect's max 2300 rpm" in limits
    assert "HS II S1 (pump): L-Connect's max 3200 rpm" in limits


def test_doctor_flags_l_connects_empty_lcd_cache(probes, devices):
    lcd = texts(doctor.run(probes, devices), "lcd", doctor.WARN)
    assert len(lcd) == 1 and "LcdInfo.Config is empty (64 bytes, all NUL)" in lcd[0]
    (probes.lconnect_data / "slv3/config/LcdInfo.Config").write_text('{"69F1BC42741E1666": 7}')
    assert texts(doctor.run(probes, devices), "lcd", doctor.WARN) == []


def test_missing_dlls_fail(probes, devices):
    probes.yuz_dll.unlink()
    findings = doctor.run(probes, devices)
    assert doctor.exit_code(findings) == 1
    assert any("yuz.dll missing" in t for t in texts(findings, "dll", doctor.FAIL))


def test_ownership_says_who_commands_the_fans(probes, devices):
    owner = texts(doctor.run(probes, devices), "owner")
    assert owner[0] == "L-Connect owns the lights and cooling now (running: L-Connect-Service)"
    assert "service LConnectServiceWatcher: RUNNING" in owner
    probes.processes = lambda: []
    warn = texts(doctor.run(probes, devices), "owner", doctor.WARN)
    assert warn == ["no L-Connect process is running: nothing of L-Connect's is commanding the fans or pump"]


def test_ownership_is_skipped_off_windows(probes, devices):
    def never():
        raise AssertionError("no process probe off Windows")

    probes.windows, probes.processes, probes.services = False, never, never
    assert texts(doctor.run(probes, devices), "owner") == ["not Windows: L-Connect process and service checks skipped"]


def test_a_missing_registry_fails(probes, devices):
    shutil.rmtree(probes.lconnect_data)
    findings = doctor.run(probes, devices)
    assert doctor.exit_code(findings) == 1
    assert "no L-Connect registry" in texts(findings, "registry", doctor.FAIL)[0]


def test_devices_toml_drift_is_named(probes, devices):
    devices = [d for d in devices if d.name != "bottom fans"]
    devices[0].led_count = 26
    warn = texts(doctor.run(probes, devices), "devices", doctor.WARN)
    assert "78:f3:ae:72:ab:3c (TL W_G6) is bound in L-Connect but named nowhere in devices.toml" in warn
    assert f"{devices[0].name}: devices.toml has 26 LEDs, L-Connect has 52" in warn


def test_doctor_compares_the_snapshot_with_l_connect(probes, devices):
    assert "no inventory snapshot" in texts(doctor.run(probes, devices), "snapshot")[0]
    inventory.write_snapshot(inventory.build_snapshot(inventory.read_vendor_files(probes.lconnect_data)), probes.snapshot)
    assert texts(doctor.run(probes, devices), "snapshot", doctor.WARN) == []
    saved = probes.lconnect_data / "slv3/config/savedDevices.config"
    saved.write_text(saved.read_text(encoding="utf-8-sig").replace('"LedNum":78', '"LedNum":52'), encoding="utf-8-sig")
    warn = texts(doctor.run(probes, devices), "snapshot", doctor.WARN)
    assert len(warn) == 1 and "78:f3:ae:72:ab:3c: led_num 78 -> 52" in warn[0]


def test_doctor_writes_nothing(probes, devices):
    before = {p: p.read_bytes() for p in probes.lconnect_data.rglob("*") if p.is_file()}
    doctor.run(probes, devices)
    after = {p: p.read_bytes() for p in probes.lconnect_data.rglob("*") if p.is_file()}
    assert after == before and not probes.snapshot.exists()


def test_doctor_opens_no_usb_device(probes, devices, monkeypatch):
    import usb.core

    def refuse(*a, **kw):
        raise AssertionError("doctor must not enumerate or open USB devices")

    monkeypatch.setattr(usb.core, "find", refuse)
    doctor.run(probes, devices)


def test_illuminate_doctor_prints_and_exits_by_the_worst_finding(probes, monkeypatch, capsys):
    from podle.cli import main

    monkeypatch.setattr(doctor.Probes, "default", classmethod(lambda cls: probes))
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[warn] slots" in out and "max 2300 rpm" in out
    probes.libusb_dll.unlink()
    assert main(["doctor"]) == 1
