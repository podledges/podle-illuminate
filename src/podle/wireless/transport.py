"""USB transport for the Lian Li wireless RF sender dongle (SLV3TX).

Dry-run is the default: ``DryRunTransport`` records packets and never touches
USB. ``UsbTransport`` writes for real and is guarded:

* it refuses to open while L-Connect (app or service) is running;
* ``write`` only accepts 64-byte RF packets (``0x10``) whose RF payload is an
  effect upload (``0x12 0x20``), so fan/pump PWM commands cannot be sent;
* if several sender dongles are present it requires an explicit index.

Endpoint, timeout and VID/PIDs mirror ``slv3.WinUsb`` (``InitRFDev`` / ``RfSend``).
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .packets import RF_CMD, RF_SUB_EFFECT, USB_CMD_RF, USB_PACKET_LEN, UploadPlan

SENDER_IDS = ((0x0416, 0x8040), (0x1A86, 0xE304))
EP_OUT = 0x01
EP_IN = 0x81
WRITE_TIMEOUT_MS = 100
READ_TIMEOUT_MS = 500
CMD_QUERY_MASTER = 0x11  # MasterDevice.QuerryMasterMac: read-only, returns the dongle's MAC
LIBUSB_DLL = Path(r"C:\Program Files\Lian-Li\L-Connect 3\libusb-1.0.dll")
LCONNECT_PROCESSES = ("L-Connect 3", "L-Connect-Service", "L-Connect-Service-Watcher")


class Transport(Protocol):
    def open(self) -> None: ...
    def write(self, packet: bytes) -> None: ...
    def close(self) -> None: ...


def check_effect_packet(packet: bytes) -> None:
    """Raise unless ``packet`` is a USB chunk of an RF effect upload."""
    if len(packet) != USB_PACKET_LEN:
        raise ValueError(f"USB packet must be {USB_PACKET_LEN} bytes, got {len(packet)}")
    if packet[0] != USB_CMD_RF:
        raise PermissionError(f"refusing non-RF USB command 0x{packet[0]:02x}")
    if packet[1] == 0 and (packet[4] != RF_CMD or packet[5] != RF_SUB_EFFECT):
        raise PermissionError(f"refusing RF payload 0x{packet[4]:02x} 0x{packet[5]:02x}; only effect uploads are allowed")
    if packet[1] > 3:
        raise ValueError("RF chunk sequence must be 0..3")


@dataclass
class DryRunTransport:
    """Records what would be sent. Never touches USB."""

    packets: list[bytes] = field(default_factory=list)
    is_open: bool = False

    def open(self) -> None:
        self.is_open = True

    def write(self, packet: bytes) -> None:
        if not self.is_open:
            raise RuntimeError("transport not open")
        check_effect_packet(packet)
        self.packets.append(bytes(packet))

    def close(self) -> None:
        self.is_open = False


def running_lconnect_processes() -> list[str]:
    out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, check=False).stdout
    names = {line.split('","')[0].strip('"').removesuffix(".exe") for line in out.splitlines() if line}
    return sorted(n for n in names if n in LCONNECT_PROCESSES)


class UsbTransport:
    """Real writes to the RF sender. Use as a context manager."""

    def __init__(self, index: int | None = None, libusb_dll: Path = LIBUSB_DLL):
        self.index = index
        self.libusb_dll = libusb_dll
        self._dev = None

    @staticmethod
    def _backend(dll: Path):
        import usb.backend.libusb1 as libusb1

        backend = libusb1.get_backend(find_library=lambda _: str(dll))
        if backend is None:
            raise RuntimeError(f"could not load libusb from {dll}")
        return backend

    @classmethod
    def list_senders(cls, libusb_dll: Path = LIBUSB_DLL) -> list:
        import usb.core

        backend = cls._backend(libusb_dll)
        found = []
        for vid, pid in SENDER_IDS:
            found += list(usb.core.find(find_all=True, idVendor=vid, idProduct=pid, backend=backend) or [])
        return found

    def open(self) -> None:
        import usb.util

        running = running_lconnect_processes()
        if running:
            raise RuntimeError(f"L-Connect is running ({', '.join(running)}); close it fully before sending")
        senders = self.list_senders(self.libusb_dll)
        if not senders:
            raise RuntimeError("no RF sender dongle found")
        if len(senders) > 1 and self.index is None:
            raise RuntimeError(f"{len(senders)} sender dongles found; pass an explicit index")
        dev = senders[self.index or 0]
        dev.set_configuration()
        usb.util.claim_interface(dev, 0)
        self._dev = dev

    def write(self, packet: bytes) -> None:
        if self._dev is None:
            raise RuntimeError("transport not open")
        check_effect_packet(packet)
        n = self._dev.write(EP_OUT, packet, timeout=WRITE_TIMEOUT_MS)
        if n != len(packet):
            raise IOError(f"short write: {n}/{len(packet)}")

    def query_master(self, channel: int) -> tuple[str, int]:
        """(dongle MAC, firmware version). The one non-effect command allowed: a read-only query."""
        if self._dev is None:
            raise RuntimeError("transport not open")
        req = bytearray(USB_PACKET_LEN)
        req[0] = CMD_QUERY_MASTER
        req[1] = channel
        self._dev.write(EP_OUT, bytes(req), timeout=WRITE_TIMEOUT_MS)
        resp = bytes(self._dev.read(EP_IN, USB_PACKET_LEN, timeout=READ_TIMEOUT_MS))
        if len(resp) < 13 or resp[0] != CMD_QUERY_MASTER:
            raise IOError(f"unexpected reply {resp[:16].hex(' ')}")
        return ":".join(f"{b:02x}" for b in resp[1:7]), (resp[11] << 8) | resp[12]

    def close(self) -> None:
        if self._dev is not None:
            import usb.util

            try:
                usb.util.release_interface(self._dev, 0)
            finally:
                usb.util.dispose_resources(self._dev)
                self._dev = None

    def __enter__(self) -> "UsbTransport":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def execute(plan: UploadPlan, transport: Transport, sleep: Callable[[float], None] = time.sleep) -> float:
    """Replay ``plan`` on an open transport. Returns elapsed seconds."""
    start = time.perf_counter()
    for step in plan.steps:
        for pkt in step.usb_packets:
            transport.write(pkt)
        if step.delay_after_s:
            sleep(step.delay_after_s)
    return time.perf_counter() - start
