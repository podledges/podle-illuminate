"""Bluetooth LE output for LED DMX controllers used by the LED LAMP phone app.

The controller exposes the common FFE0 service and accepts nine-byte commands on FFE1.
Only the latest colour is retained, so a slow BLE link cannot build an unbounded queue.
Dry-run is the default and never imports or opens a Bluetooth library.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np

from podle.config import Device
from podle.outputs.base import Output

SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
CHAR_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"
NAME_PREFIXES = ("LED DMX", "LEDDMX", "LED-DMX")
COLOR_ORDERS = ("rgb", "rbg", "grb", "gbr", "brg", "bgr")
COLOR_ORDER_OPTIONS = ("auto", *COLOR_ORDERS)


def _channel(value: int) -> int:
    value = int(value)
    if not 0 <= value <= 255:
        raise ValueError(f"colour channel must be 0..255, got {value}")
    return value


def power_frame(on: bool) -> bytes:
    """Build the LED DMX power command."""
    return bytes((0x7B, 0xFF, 0x04, 0x03 if on else 0x02, 0xFF, 0xFF, 0xFF, 0xFF, 0xBF))


def color_frame(rgb: tuple[int, int, int], order: str = "gbr") -> bytes:
    """Build a solid-colour command, with configurable controller channel order."""
    if order not in COLOR_ORDERS:
        raise ValueError(f"colour order must be one of {', '.join(COLOR_ORDERS)}, got {order!r}")
    channels = {"r": _channel(rgb[0]), "g": _channel(rgb[1]), "b": _channel(rgb[2])}
    return bytes((0x7B, 0xFF, 0x07, *(channels[key] for key in order), 0x00, 0xFF, 0xBF))


def brightness_frame(percent: int) -> bytes:
    """Build the controller's 0..100 percent brightness command."""
    percent = int(percent)
    if not 0 <= percent <= 100:
        raise ValueError(f"brightness must be 0..100, got {percent}")
    level = percent * 32 // 100
    return bytes((0x7B, 0xFF, 0x01, level, percent, 0x00, 0xFF, 0xFF, 0xBF))


def pattern_frame(index: int) -> bytes:
    """Build a built-in pattern command for the documented 1..210 range."""
    index = int(index)
    if not 1 <= index <= 210:
        raise ValueError(f"pattern must be 1..210, got {index}")
    return bytes((0x7B, 0xFF, 0x03, index, 0xFF, 0xFF, 0xFF, 0xFF, 0xBF))


@dataclass(frozen=True)
class LedDmxAdvertisement:
    name: str
    address: str


class LedDmxBackend(Protocol):
    async def scan(self, timeout: float) -> list[LedDmxAdvertisement]: ...
    async def find(self, name: str, address: str | None, timeout: float): ...
    async def connect(self, device, timeout: float): ...
    async def write(self, client, data: bytes) -> None: ...
    async def disconnect(self, client) -> None: ...


class BleakBackend:
    """Lazy Bleak adapter, so dry runs and non-Windows tests do not require Bleak."""

    @staticmethod
    def _bleak():
        try:
            from bleak import BleakClient, BleakScanner
        except ImportError as e:
            raise RuntimeError("Bluetooth support is not installed; run: pip install -e .") from e
        return BleakClient, BleakScanner

    async def scan(self, timeout: float) -> list[LedDmxAdvertisement]:
        _, scanner = self._bleak()
        devices = await scanner.discover(timeout=timeout)
        return [
            LedDmxAdvertisement(d.name, d.address)
            for d in devices
            if d.name and d.name.upper().startswith(tuple(prefix.upper() for prefix in NAME_PREFIXES))
        ]

    async def find(self, name: str, address: str | None, timeout: float):
        _, scanner = self._bleak()
        devices = await scanner.discover(timeout=timeout)
        if address:
            wanted = address.casefold()
            return next((d for d in devices if d.address.casefold() == wanted), None)
        prefixes = NAME_PREFIXES if name.upper() == "LED DMX" else (name,)
        wanted = tuple(prefix.upper() for prefix in prefixes)
        return next((d for d in devices if d.name and d.name.upper().startswith(wanted)), None)

    async def connect(self, device, timeout: float):
        client_type, _ = self._bleak()
        client = client_type(device, timeout=timeout)
        await client.connect()
        if client.services.get_characteristic(CHAR_UUID) is None:
            await client.disconnect()
            raise RuntimeError(f"LED DMX characteristic {CHAR_UUID} was not found")
        return client

    async def write(self, client, data: bytes) -> None:
        await client.write_gatt_char(CHAR_UUID, data, response=False)

    async def disconnect(self, client) -> None:
        if client.is_connected:
            await client.disconnect()


async def scan_leddmx(timeout: float = 8.0, backend: LedDmxBackend | None = None) -> list[LedDmxAdvertisement]:
    """Read-only BLE discovery for LED DMX advertisements."""
    return await (backend or BleakBackend()).scan(timeout)


@dataclass
class LedDmxStats:
    writes: int = 0
    color_updates: int = 0
    device_name: str = ""
    address: str = ""
    errors: deque = field(default_factory=lambda: deque(maxlen=20))


class LedDmxOutput(Output):
    """Render all PodleIlluminate devices to one solid LED DMX colour."""

    name = "leddmx"

    def __init__(
        self,
        devices: list[Device],
        *,
        send: bool = False,
        name: str = "LED DMX",
        address: str | None = None,
        color_order: str = "auto",
        rate_hz: float = 5.0,
        scan_timeout: float = 8.0,
        connect_timeout: float = 15.0,
        backend: LedDmxBackend | None = None,
        clock=time.perf_counter,
    ):
        if not devices:
            raise ValueError("LED DMX output needs at least one rendered device")
        if color_order not in COLOR_ORDER_OPTIONS:
            raise ValueError(f"colour order must be one of {', '.join(COLOR_ORDER_OPTIONS)}")
        if rate_hz <= 0:
            raise ValueError("LED DMX rate must be positive")
        if scan_timeout <= 0 or connect_timeout <= 0:
            raise ValueError("LED DMX scan and connection timeouts must be positive")
        self.send_for_real = bool(send)
        self.device_name = name
        self.address = address
        self.color_order = color_order
        self._resolved_color_order = "gbr" if color_order == "auto" else color_order
        self.rate_hz = float(rate_hz)
        self.scan_timeout = float(scan_timeout)
        self.connect_timeout = float(connect_timeout)
        self._backend = backend or BleakBackend()
        self._clock = clock
        self._names = tuple(d.name for d in devices)
        self._led_count = sum(d.led_count for d in devices)
        self._sum = np.zeros(3, np.uint64)
        self._part = np.zeros(3, np.uint64)
        self._rgb = bytearray(3)
        self._rgb_lock = threading.Lock()
        self._next_send = 0.0
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._startup_error = ""
        self.stats = LedDmxStats()

    def open(self) -> None:
        self._next_send = 0.0
        if not self.send_for_real:
            return
        self._stop.clear()
        self._wake.clear()
        self._ready.clear()
        self._startup_error = ""
        self._thread = threading.Thread(target=self._thread_main, name="podle-leddmx", daemon=True)
        self._thread.start()
        wait_s = self.scan_timeout + self.connect_timeout + 2.0
        if not self._ready.wait(wait_s):
            self.close()
            raise RuntimeError(f"LED DMX did not finish discovery and connection within {wait_s:g} s")
        if self._startup_error:
            error = self._startup_error
            self.close()
            raise RuntimeError(error)

    def send(self, frames: dict[str, np.ndarray]) -> None:
        now = self._clock()
        if now < self._next_send:
            return
        self._next_send = now + 1.0 / self.rate_hz
        total = self._sum
        total.fill(0)
        for name in self._names:
            np.add.reduce(frames[name], axis=0, dtype=np.uint64, out=self._part)
            np.add(total, self._part, out=total)
        np.floor_divide(total, self._led_count, out=total)
        with self._rgb_lock:
            self._rgb[0] = total[0]
            self._rgb[1] = total[1]
            self._rgb[2] = total[2]
        self.stats.color_updates += 1
        if self.send_for_real:
            self._wake.set()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=self.scan_timeout + self.connect_timeout + 2.0)
            if thread.is_alive():
                self.stats.errors.append("Bluetooth worker did not stop")

    def _thread_main(self) -> None:
        asyncio.run(self._run())

    async def _run(self) -> None:
        client = None
        try:
            device = await self._backend.find(self.device_name, self.address, self.scan_timeout)
            if device is None:
                raise RuntimeError(
                    f"{self.device_name!r} is not advertising over Bluetooth; the LED LAMP phone app may "
                    "already hold its only connection. PodleIlluminate did not disconnect the phone."
                )
            try:
                client = await self._backend.connect(device, self.connect_timeout)
            except Exception as e:
                raise RuntimeError(
                    f"found {getattr(device, 'name', self.device_name)!r} but could not connect; the LED LAMP "
                    f"phone app may hold its only connection. PodleIlluminate did not disconnect it: {e}"
                ) from e
            self.stats.device_name = getattr(device, "name", self.device_name) or self.device_name
            self.stats.address = getattr(device, "address", self.address) or (self.address or "")
            if self.color_order == "auto":
                model = self.stats.device_name.upper().replace(" ", "").replace("-", "")
                self._resolved_color_order = "rbg" if model.startswith("LEDDMX03") else "gbr"
            powered = False
            self._ready.set()
            while not self._stop.is_set():
                if self._wake.is_set():
                    self._wake.clear()
                    with self._rgb_lock:
                        rgb = (self._rgb[0], self._rgb[1], self._rgb[2])
                    if not powered:
                        await self._backend.write(client, power_frame(True))
                        self.stats.writes += 1
                        powered = True
                    await self._backend.write(client, color_frame(rgb, self._resolved_color_order))
                    self.stats.writes += 1
                await asyncio.sleep(0.02)
        except Exception as e:
            message = f"{type(e).__name__}: {e}"
            if not self._ready.is_set():
                self._startup_error = message
                self._ready.set()
            else:
                self.stats.errors.append(message)
        finally:
            if client is not None:
                try:
                    await self._backend.disconnect(client)
                except Exception as e:
                    self.stats.errors.append(f"disconnect: {type(e).__name__}: {e}")
            self._ready.set()
