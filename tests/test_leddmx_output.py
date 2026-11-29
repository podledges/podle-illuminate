import asyncio
import time
from types import SimpleNamespace

import numpy as np
import pytest

from podle.config import Device
from podle.outputs.leddmx import (
    CHAR_UUID,
    BleakBackend,
    LedDmxAdvertisement,
    LedDmxCharacteristicMissing,
    LedDmxOutput,
    color_frame,
    power_frame,
    scan_leddmx,
)


def test_leddmx_command_frames():
    assert power_frame() == bytes.fromhex("7b ff 04 03 ff ff ff ff bf")
    assert color_frame((1, 2, 3), "gbr") == bytes.fromhex("7b ff 07 02 03 01 00 ff bf")


def test_leddmx_color_frame_rejects_out_of_range_channels():
    with pytest.raises(ValueError, match="0..255"):
        color_frame((256, 0, 0))


def test_leddmx_color_frame_rejects_undocumented_channel_order():
    with pytest.raises(ValueError, match="gbr, rbg"):
        color_frame((1, 2, 3), "rgb")


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeBackend:
    def __init__(self, *, found=True, connect_error=None, name="LED DMX 00-1234", write_error_after=None):
        self.device = SimpleNamespace(name=name, address="AA:BB:CC:DD:EE:FF") if found else None
        self.connect_error = connect_error
        self.write_error_after = write_error_after
        self.writes = []
        self.disconnected = False

    async def scan(self, timeout):
        return [] if self.device is None else [LedDmxAdvertisement(self.device.name, self.device.address)]

    async def find(self, timeout):
        return self.device

    async def connect(self, device, timeout):
        if self.connect_error:
            raise self.connect_error
        return object()

    async def write(self, client, data):
        if self.write_error_after is not None and len(self.writes) >= self.write_error_after:
            raise OSError("link lost")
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
        "a": np.array([[12, 24, 36], [12, 24, 36]], np.uint8),
        "b": np.array([[6, 12, 18]], np.uint8),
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
    assert tuple(out._rgb) == (10, 20, 30)
    assert out.stats.color_updates == 1
    assert out.stats.writes == 0


def test_real_output_connects_writes_latest_colour_and_disconnects():
    backend = FakeBackend()
    out = LedDmxOutput(small_devices(), send=True, backend=backend)
    out.open()
    try:
        out.send(small_frames())
        wait_for(lambda: len(backend.writes) == 2)
    finally:
        out.close()
    assert backend.writes == [
        bytes.fromhex("7b ff 04 03 ff ff ff ff bf"),
        bytes.fromhex("7b ff 07 14 1e 0a 00 ff bf"),
    ]
    assert out.stats.device_name == "LED DMX 00-1234"
    assert out.stats.address == "AA:BB:CC:DD:EE:FF"
    assert backend.disconnected


def test_auto_color_order_uses_rbg_for_leddmx03():
    backend = FakeBackend(name="LEDDMX-03-2DC9")
    out = LedDmxOutput(small_devices(), send=True, backend=backend)
    out.open()
    try:
        out.send(small_frames())
        wait_for(lambda: len(backend.writes) == 2)
    finally:
        out.close()
    assert backend.writes[-1] == bytes.fromhex("7b ff 07 0a 1e 14 00 ff bf")


def test_phone_held_connection_is_reported_without_disconnect():
    backend = FakeBackend(connect_error=OSError("device busy"))
    out = LedDmxOutput(small_devices(), send=True, backend=backend)
    with pytest.raises(RuntimeError, match="phone app may hold"):
        out.open()
    assert not backend.disconnected


def test_missing_advertisement_names_radio_power_and_range():
    out = LedDmxOutput(small_devices(), send=True, backend=FakeBackend(found=False))
    with pytest.raises(RuntimeError) as caught:
        out.open()
    message = str(caught.value)
    assert "Bluetooth is switched on" in message
    assert "has power" in message
    assert "in range" in message
    assert "phone app" not in message


def test_missing_characteristic_does_not_blame_the_phone_app():
    missing = LedDmxCharacteristicMissing(f"LED DMX characteristic {CHAR_UUID} was not found")
    out = LedDmxOutput(small_devices(), send=True, backend=FakeBackend(connect_error=missing))
    with pytest.raises(RuntimeError) as caught:
        out.open()
    assert CHAR_UUID in str(caught.value)
    assert "phone app" not in str(caught.value)


def test_worker_death_mid_run_is_surfaced_instead_of_freezing_silently():
    clock = Clock()
    backend = FakeBackend(write_error_after=2)
    out = LedDmxOutput(small_devices(), send=True, backend=backend, clock=clock)
    out.open()
    try:
        out.send(small_frames())
        wait_for(lambda: len(backend.writes) == 2)
        clock.t += 1.0
        out.send(small_frames())
        wait_for(lambda: len(out.stats.errors) == 1)
        clock.t += 1.0
        with pytest.raises(RuntimeError, match="BLE worker died"):
            out.send(small_frames())
    finally:
        out.close()
    assert tuple(out._rgb) == (10, 20, 30)


def test_dry_run_excludes_unplugged_devices_from_the_average():
    clock = Clock()
    out = LedDmxOutput(small_devices(), exclude=["b"], clock=clock)
    out.open()
    try:
        out.send(small_frames())
    finally:
        out.close()
    assert tuple(out._rgb) == (12, 24, 36)


def test_names_reports_the_devices_left_in_the_average():
    assert LedDmxOutput(small_devices()).names == ("a", "b")
    assert LedDmxOutput(small_devices(), exclude=["b"]).names == ("a",)


def test_exclude_that_matches_nothing_is_rejected():
    with pytest.raises(ValueError, match="match no device"):
        LedDmxOutput(small_devices(), exclude=["TL W_G4"])


def test_empty_exclude_token_does_not_silently_drop_roleless_devices():
    devices = [*small_devices(), Device("c", "", "strimer", 1, role="gpu")]
    with pytest.raises(ValueError, match="match no device"):
        LedDmxOutput(devices, exclude=[""])


class FakeBleakClient:
    def __init__(self, characteristic):
        self.characteristic = characteristic
        self.connected = False
        self.disconnected = False
        self.services = SimpleNamespace(get_characteristic=self._get_characteristic)

    def _get_characteristic(self, uuid):
        return self.characteristic if uuid == CHAR_UUID else None

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.disconnected = True


def bleak_backend_for(client, monkeypatch):
    backend = BleakBackend()
    monkeypatch.setattr(backend, "_bleak", lambda: (lambda device, timeout: client, object))
    return backend


def test_connect_rejects_a_device_without_the_leddmx_characteristic(monkeypatch):
    client = FakeBleakClient(None)
    backend = bleak_backend_for(client, monkeypatch)
    with pytest.raises(LedDmxCharacteristicMissing, match=CHAR_UUID):
        asyncio.run(backend.connect(SimpleNamespace(name="LEDDMX-03-2DC9"), 0.1))
    assert client.connected
    assert client.disconnected


def test_connect_keeps_the_link_when_the_characteristic_is_present(monkeypatch):
    client = FakeBleakClient(object())
    backend = bleak_backend_for(client, monkeypatch)
    assert asyncio.run(backend.connect(SimpleNamespace(name="LEDDMX-03-2DC9"), 0.1)) is client
    assert client.connected
    assert not client.disconnected


def test_name_matching_ignores_spaces_and_hyphens(monkeypatch):
    wanted = SimpleNamespace(name="LEDDMX-03-2DC9", address="41:42:10:B3:2D:C9")
    other = SimpleNamespace(name="Galaxy Buds", address="11:22:33:44:55:66")

    class Scanner:
        @staticmethod
        async def discover(timeout):
            return [other, wanted]

    backend = BleakBackend()
    monkeypatch.setattr(backend, "_bleak", lambda: (object, Scanner))
    assert asyncio.run(backend.find(0.1)) is wanted
    assert asyncio.run(backend.scan(0.1)) == [LedDmxAdvertisement("LEDDMX-03-2DC9", "41:42:10:B3:2D:C9")]


def test_read_only_scan_uses_backend():
    backend = FakeBackend()
    assert asyncio.run(scan_leddmx(0.1, backend)) == [
        LedDmxAdvertisement("LED DMX 00-1234", "AA:BB:CC:DD:EE:FF")
    ]
