import asyncio
import time
from types import SimpleNamespace

import numpy as np
import pytest

from podle.config import Device
from podle.outputs.leddmx import (
    BleakBackend,
    LedDmxAdvertisement,
    LedDmxOutput,
    brightness_frame,
    color_frame,
    pattern_frame,
    power_frame,
    scan_leddmx,
)


def test_leddmx_command_frames():
    assert power_frame(True) == bytes.fromhex("7b ff 04 03 ff ff ff ff bf")
    assert power_frame(False) == bytes.fromhex("7b ff 04 02 ff ff ff ff bf")
    assert color_frame((1, 2, 3), "gbr") == bytes.fromhex("7b ff 07 02 03 01 00 ff bf")
    assert brightness_frame(50) == bytes.fromhex("7b ff 01 10 32 00 ff ff bf")
    assert pattern_frame(210) == bytes.fromhex("7b ff 03 d2 ff ff ff ff bf")


@pytest.mark.parametrize(
    ("fn", "value", "message"),
    [
        (lambda value: color_frame((value, 0, 0)), 256, "0..255"),
        (brightness_frame, 101, "0..100"),
        (pattern_frame, 0, "1..210"),
    ],
)
def test_leddmx_command_frames_reject_invalid_values(fn, value, message):
    with pytest.raises(ValueError, match=message):
        fn(value)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeBackend:
    def __init__(self, *, found=True, connect_error=None, name="LED DMX 00-1234"):
        self.device = SimpleNamespace(name=name, address="AA:BB:CC:DD:EE:FF") if found else None
        self.connect_error = connect_error
        self.writes = []
        self.disconnected = False

    async def scan(self, timeout):
        return [] if self.device is None else [LedDmxAdvertisement(self.device.name, self.device.address)]

    async def find(self, name, address, timeout):
        return self.device

    async def connect(self, device, timeout):
        if self.connect_error:
            raise self.connect_error
        return object()

    async def write(self, client, data):
        self.writes.append(bytes(data))

    async def disconnect(self, client):
        self.disconnected = True


def small_devices():
    return [
        Device("a", "", "fans", 2, segments=1),
        Device("b", "", "pump", 1),
    ]


def small_frames():
    return {
        "a": np.array([[30, 0, 0], [30, 0, 0]], np.uint8),
        "b": np.array([[0, 60, 0]], np.uint8),
    }


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


def test_dry_run_averages_rendered_devices_without_bluetooth():
    clock = Clock()
    out = LedDmxOutput(small_devices(), clock=clock)
    out.open()
    try:
        out.send(small_frames())
    finally:
        out.close()
    assert tuple(out._rgb) == (20, 20, 0)
    assert out.stats.color_updates == 1
    assert out.stats.writes == 0


def test_real_output_connects_writes_latest_colour_and_disconnects():
    backend = FakeBackend()
    out = LedDmxOutput(small_devices(), send=True, backend=backend, scan_timeout=0.1, connect_timeout=0.1)
    out.open()
    try:
        out.send(small_frames())
        wait_for(lambda: len(backend.writes) == 2)
    finally:
        out.close()
    assert backend.writes == [power_frame(True), color_frame((20, 20, 0), "gbr")]
    assert out.stats.device_name == "LED DMX 00-1234"
    assert out.stats.address == "AA:BB:CC:DD:EE:FF"
    assert backend.disconnected


def test_auto_color_order_uses_rbg_for_leddmx03():
    backend = FakeBackend(name="LEDDMX-03-2DC9")
    out = LedDmxOutput(small_devices(), send=True, backend=backend, scan_timeout=0.1, connect_timeout=0.1)
    out.open()
    try:
        out.send(small_frames())
        wait_for(lambda: len(backend.writes) == 2)
    finally:
        out.close()
    assert backend.writes[-1] == color_frame((20, 20, 0), "rbg")


def test_phone_held_connection_is_reported_without_disconnect():
    backend = FakeBackend(connect_error=OSError("device busy"))
    out = LedDmxOutput(small_devices(), send=True, backend=backend, scan_timeout=0.1, connect_timeout=0.1)
    with pytest.raises(RuntimeError, match="phone app may hold"):
        out.open()
    assert not backend.disconnected


def test_default_name_matches_leddmx_without_a_space(monkeypatch):
    device = SimpleNamespace(name="LEDDMX-03-2DC9", address="41:42:10:B3:2D:C9")

    class Scanner:
        @staticmethod
        async def discover(timeout):
            return [device]

    backend = BleakBackend()
    monkeypatch.setattr(backend, "_bleak", lambda: (object, Scanner))
    assert asyncio.run(backend.find("LED DMX", None, 0.1)) is device


def test_read_only_scan_uses_backend():
    backend = FakeBackend()
    assert asyncio.run(scan_leddmx(0.1, backend)) == [
        LedDmxAdvertisement("LED DMX 00-1234", "AA:BB:CC:DD:EE:FF")
    ]
