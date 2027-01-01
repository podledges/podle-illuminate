"""USB transport for the Lian Li wireless RF sender dongle (SLV3TX).

Dry-run is the default: ``DryRunTransport`` records packets and never touches
USB. ``UsbTransport`` writes for real and is guarded:

* it refuses to open while L-Connect (app or service) is running;
* ``write`` only accepts 64-byte RF packets (``0x10``) whose RF payload is an
  effect upload (``0x12 0x20``) or an LCD settings block (``0x12 0x21``) with a
  fast-only pump code, so fan PWM and other commands cannot be sent. Only a
  payload's first packet names its command, so the other three are accepted
  only straight after a first one that passed, on the same route;
* ``write_fan`` always refuses. The dry run's one records a fan command, once
  cooling has given it the proven envelopes to check against;
* if several sender dongles are present it requires an explicit index.

Endpoint, timeout and VID/PIDs mirror ``slv3.WinUsb`` (``InitRFDev`` / ``RfSend``).
"""

from __future__ import annotations

import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .aio import MAX_SAFE_PUMP_CODE, PUMP_CODE_RF, RF_SUB_AIO
from .packets import RF_CMD, RF_SUB_EFFECT, USB_CMD_RF, USB_PACKET_LEN, UploadPlan, usb_packets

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
    """Raise unless ``packet`` is a USB chunk of an allowed RF payload:
    an effect upload (``0x12 0x20``), or an LCD settings block (``0x12 0x21``) whose pump code is safe."""
    if len(packet) != USB_PACKET_LEN:
        raise ValueError(f"USB packet must be {USB_PACKET_LEN} bytes, got {len(packet)}")
    if packet[0] != USB_CMD_RF:
        raise PermissionError(f"refusing non-RF USB command 0x{packet[0]:02x}")
    if packet[1] > 3:
        raise ValueError("RF chunk sequence must be 0..3")
    if packet[1] != 0:
        return
    if packet[4] != RF_CMD or packet[5] not in (RF_SUB_EFFECT, RF_SUB_AIO):
        raise PermissionError(f"refusing RF payload 0x{packet[4]:02x} 0x{packet[5]:02x}; only effect and LCD packets are allowed")
    if packet[5] == RF_SUB_AIO:
        code = (packet[4 + PUMP_CODE_RF] << 8) | packet[4 + PUMP_CODE_RF + 1]
        if code > MAX_SAFE_PUMP_CODE:
            raise PermissionError(f"refusing LCD packet with pump code {code} (> {MAX_SAFE_PUMP_CODE}, could slow the pump)")


class PacketGuard:
    """``check_effect_packet`` for a stream: packets 1..3 of a payload must follow its accepted packet 0.

    A new payload may start at any time, which is how a run recovers from a write that failed.
    """

    def __init__(self) -> None:
        self._next = 0  # the continuation due, or 0 when only a new payload may start
        self._route: tuple[int, int] | None = None

    def check(self, packet: bytes) -> None:
        due, self._next = self._next, 0  # a refusal ends the payload
        check_effect_packet(packet)
        seq, route = packet[1], (packet[2], packet[3])
        if seq and (seq != due or route != self._route):
            raise PermissionError(f"refusing RF chunk {seq}: it does not continue an accepted payload")
        self._route = route
        self._next = (seq + 1) % 4

    def reset(self) -> None:
        self._next = 0


@dataclass
class DryRunTransport:
    """Records what would be sent (the last 4096 packets, plus a total count). Never touches USB."""

    packets: deque = field(default_factory=lambda: deque(maxlen=4096))
    count: int = 0
    is_open: bool = False
    # Raises unless (payload, channel, rx_type) is a proven fan command. None: no fan commands.
    fan_check: Callable[[bytes, int, int], None] | None = None
    _guard: PacketGuard = field(default_factory=PacketGuard, repr=False)

    def open(self) -> None:
        self.is_open = True

    def write(self, packet: bytes) -> None:
        if not self.is_open:
            raise RuntimeError("transport not open")
        self._guard.check(packet)
        self._record(packet)

    def write_fan(self, payload: bytes, channel: int, rx_type: int) -> None:
        if not self.is_open:
            raise RuntimeError("transport not open")
        if self.fan_check is None:
            raise PermissionError("refusing a fan command: this run does not manage cooling")
        self.fan_check(payload, channel, rx_type)
        self._guard.reset()
        for packet in usb_packets(payload, channel, rx_type):
            self._record(packet)

    def _record(self, packet: bytes) -> None:
        self.packets.append(bytes(packet))
        self.count += 1

    def close(self) -> None:
        self.is_open = False


def running_lconnect_processes() -> list[str]:
    out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, check=False,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    names = {line.split('","')[0].strip('"').removesuffix(".exe") for line in out.splitlines() if line}
    return sorted(n for n in names if n in LCONNECT_PROCESSES)


class UsbTransport:
    """Real writes to the RF sender. Use as a context manager."""

    def __init__(self, index: int | None = None, libusb_dll: Path = LIBUSB_DLL):
        self.index = index
        self.libusb_dll = libusb_dll
        self._dev = None
        self._guard = PacketGuard()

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

    @classmethod
    def require_senders(cls, libusb_dll: Path = LIBUSB_DLL) -> list:
        """Every sender dongle attached, or a refusal saying there is nothing here to drive.

        Counting them claims nothing, so the answer is the same while L-Connect still owns them:
        a run with no dongle can refuse before anything has been taken away from the user.
        """
        senders = cls.list_senders(libusb_dll)
        if not senders:
            raise RuntimeError("no RF sender dongle found")
        return senders

    def open(self) -> None:
        import usb.util

        running = running_lconnect_processes()
        if running:
            raise RuntimeError(f"L-Connect is running ({', '.join(running)}); close it fully before sending")
        senders = self.require_senders(self.libusb_dll)
        if len(senders) > 1 and self.index is None:
            raise RuntimeError(f"{len(senders)} sender dongles found; pass an explicit index")
        dev = senders[self.index or 0]
        dev.set_configuration()
        usb.util.claim_interface(dev, 0)
        self._dev = dev

    def write(self, packet: bytes) -> None:
        if self._dev is None:
            raise RuntimeError("transport not open")
        self._guard.check(packet)
        try:
            n = self._dev.write(EP_OUT, packet, timeout=WRITE_TIMEOUT_MS)
            if n != len(packet):
                raise IOError(f"short write: {n}/{len(packet)}")
        except Exception:
            self._guard.reset()  # the rest of a payload with a hole in it must not follow
            raise

    def write_fan(self, payload: bytes, channel: int, rx_type: int) -> None:
        """Always refused: live fan control is locked until a real capture is approved (docs/cooling.md)."""
        raise PermissionError("refusing a fan command: live fan control is locked (docs/cooling.md)")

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

    @classmethod
    def for_master(cls, master_mac: str, channel: int, libusb_dll: Path = LIBUSB_DLL) -> "UsbTransport":
        """Open whichever sender dongle reports ``master_mac`` (dongle order can change after a replug)."""
        found = []
        for i in range(len(cls.list_senders(libusb_dll))):
            t = cls(index=i, libusb_dll=libusb_dll)
            t.open()
            try:
                mac, _ = t.query_master(channel)
            except Exception:
                t.close()
                raise
            if mac == master_mac.lower():
                return t
            found.append(mac)
            t.close()
        raise RuntimeError(f"no sender dongle is master {master_mac}; found {', '.join(found) or 'none'}")

    def __enter__(self) -> "UsbTransport":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def execute(
    plan: UploadPlan,
    transport: Transport,
    sleep: Callable[[float], None] = time.sleep,
    before_write: Callable[[], None] | None = None,
) -> float:
    """Replay ``plan`` on an open transport. Returns elapsed seconds."""
    start = time.perf_counter()
    for step in plan.steps:
        for pkt in step.usb_packets:
            if before_write is not None:
                before_write()
            transport.write(pkt)
        if step.delay_after_s:
            sleep(step.delay_after_s)
    return time.perf_counter() - start
