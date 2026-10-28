"""Pure packet builders for the Lian Li wireless RGB effect upload.

Mirrors ``MasterDevice.SyncRgbData`` / ``SendRfData`` in L-Connect 3 v2.1.29
(see data/wireless-protocol/report.md). Nothing here touches USB: the output is an ``UploadPlan``
that a transport can replay. Only effect packets (``0x12 0x20``) are built;
fan/pump PWM commands are deliberately not implemented.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

RF_PAYLOAD_LEN = 240
USB_PACKET_LEN = 64
USB_CHUNK_LEN = 60  # RF payload bytes per USB packet
DATA_PER_RF = 220  # compressed bytes per RF data payload
MAX_COMPRESSED_LEN = 12288  # MasterDevice.LzoMaxRgbDataLen

RF_CMD = 0x12
RF_SUB_EFFECT = 0x20
USB_CMD_RF = 0x10
BROADCAST_MAC = b"\xff" * 6

HEADER_REPEATS = 3  # header is sent once, then re-sent 3 more times
HEADER_REPEAT_DELAY_S = 0.020
AFTER_UPLOAD_DELAY_S = 0.010


def parse_mac(mac: str | bytes) -> bytes:
    if isinstance(mac, bytes):
        if len(mac) != 6:
            raise ValueError("MAC must be 6 bytes")
        return mac
    b = bytes(int(p, 16) for p in mac.split(":"))
    if len(b) != 6:
        raise ValueError(f"bad MAC {mac!r}")
    return b


def new_effect_index(now: datetime | None = None) -> bytes:
    """Milliseconds since local midnight, big-endian (``RgbEffect.RefreshIndex``)."""
    now = now or datetime.now()
    ms = int((now - now.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds() * 1000)
    return (ms & 0xFFFFFFFF).to_bytes(4, "big")


@dataclass(frozen=True)
class EffectHeader:
    device_mac: bytes
    master_mac: bytes
    effect_index: bytes
    total_frame: int
    led_num: int
    interval_ms: float
    sub_interval_ms: float = 0.0
    is_outer_match_max: int = 0
    total_sub_frame: int = 0

    def __post_init__(self) -> None:
        if len(self.effect_index) != 4:
            raise ValueError("effect_index must be 4 bytes")
        if not 0 < self.total_frame <= 0xFFFF:
            raise ValueError("total_frame out of range")
        if not 0 < self.led_num <= 0xFF:
            raise ValueError("led_num must fit in one byte")
        if not 0 < self.interval_ms < 0x10000:
            raise ValueError("interval_ms out of range")


def _base(h: EffectHeader, index: int, total: int) -> bytearray:
    p = bytearray(RF_PAYLOAD_LEN)
    p[0] = RF_CMD
    p[1] = RF_SUB_EFFECT
    p[2:8] = h.device_mac
    p[8:14] = h.master_mac
    p[14:18] = h.effect_index
    p[18] = index
    p[19] = total
    return p


def rf_payloads(h: EffectHeader, compressed: bytes) -> list[bytes]:
    """Header payload followed by 220-byte data payloads."""
    if not compressed:
        raise ValueError("empty effect data")
    if len(compressed) > MAX_COMPRESSED_LEN:
        raise ValueError(f"compressed effect is {len(compressed)} bytes; device limit is {MAX_COMPRESSED_LEN}")
    n_data = math.ceil(len(compressed) / DATA_PER_RF)
    total = n_data + 1

    head = _base(h, 0, total)
    head[20:24] = len(compressed).to_bytes(4, "big")
    head[24] = 0
    head[25:27] = h.total_frame.to_bytes(2, "big")
    head[27] = h.led_num
    head[32:34] = (int(h.interval_ms) & 0xFFFF).to_bytes(2, "big")
    head[34] = int(h.interval_ms * 100.0 % 100.0)
    head[35:37] = (int(h.sub_interval_ms) & 0xFFFF).to_bytes(2, "big")
    head[37] = h.is_outer_match_max
    head[38:40] = h.total_sub_frame.to_bytes(2, "big")
    out = [bytes(head)]

    for i in range(n_data):
        p = _base(h, i + 1, total)
        chunk = compressed[i * DATA_PER_RF : (i + 1) * DATA_PER_RF]
        p[20 : 20 + len(chunk)] = chunk
        out.append(bytes(p))
    return out


def usb_packets(rf_payload: bytes, channel: int, rx_type: int) -> list[bytes]:
    """Split one 240-byte RF payload into four 64-byte USB packets."""
    if len(rf_payload) != RF_PAYLOAD_LEN:
        raise ValueError("RF payload must be 240 bytes")
    out = []
    for seq in range(RF_PAYLOAD_LEN // USB_CHUNK_LEN):
        pkt = bytearray(USB_PACKET_LEN)
        pkt[0] = USB_CMD_RF
        pkt[1] = seq
        pkt[2] = channel
        pkt[3] = rx_type
        pkt[4:64] = rf_payload[seq * USB_CHUNK_LEN : (seq + 1) * USB_CHUNK_LEN]
        out.append(bytes(pkt))
    return out


@dataclass(frozen=True)
class Step:
    usb_packets: tuple[bytes, ...]
    delay_after_s: float = 0.0


@dataclass(frozen=True)
class UploadPlan:
    steps: tuple[Step, ...]

    @property
    def packet_count(self) -> int:
        return sum(len(s.usb_packets) for s in self.steps)

    @property
    def min_duration_s(self) -> float:
        """Lower bound from fixed delays only (USB/RF time comes on top)."""
        return sum(s.delay_after_s for s in self.steps)


def upload_plan(h: EffectHeader, compressed: bytes, channel: int, rx_type: int) -> UploadPlan:
    """Full send sequence, matching L-Connect's header repeats and delays."""
    rf = rf_payloads(h, compressed)
    head = tuple(usb_packets(rf[0], channel, rx_type))
    steps = [Step(head, HEADER_REPEAT_DELAY_S)]
    for i in range(HEADER_REPEATS):
        last = i == HEADER_REPEATS - 1
        steps.append(Step(head, 0.0 if last else HEADER_REPEAT_DELAY_S))
    for p in rf[1:]:
        steps.append(Step(tuple(usb_packets(p, channel, rx_type))))
    steps[-1] = Step(steps[-1].usb_packets, AFTER_UPLOAD_DELAY_S)
    return UploadPlan(tuple(steps))


def reassemble(rf: list[bytes]) -> tuple[dict, bytes]:
    """Inverse of ``rf_payloads``; used by tests and for decoding captures."""
    head = rf[0]
    if head[0] != RF_CMD or head[1] != RF_SUB_EFFECT or head[18] != 0:
        raise ValueError("not an effect header")
    length = int.from_bytes(head[20:24], "big")
    meta = {
        "device_mac": head[2:8],
        "master_mac": head[8:14],
        "effect_index": head[14:18],
        "total": head[19],
        "total_frame": int.from_bytes(head[25:27], "big"),
        "led_num": head[27],
        "interval_ms": int.from_bytes(head[32:34], "big") + head[34] / 100.0,
    }
    data = b"".join(p[20 : 20 + DATA_PER_RF] for p in sorted(rf[1:], key=lambda p: p[18]))
    return meta, data[:length]
