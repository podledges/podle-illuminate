"""HydroShift II wireless LCD settings packet (``0x12 0x21``). See data/hydroshift-lcd/report.md.

The same 32-byte block also carries the pump speed, so every LCD update sets the pump speed too.
``MAX_SAFE_PUMP_CODE`` limits that to fast speeds only (lower code = faster in both of L-Connect's tables).
"""

from __future__ import annotations

from dataclasses import dataclass

from .packets import RF_CMD, RF_PAYLOAD_LEN

RF_SUB_AIO = 0x21
AIO_OFFSET = 18  # aio_param starts at this RF byte
PUMP_CODE_RF = AIO_OFFSET + 28  # RF bytes 46-47
MAX_SAFE_PUMP_CODE = 330  # >= 2800 rpm (H2S table), >= ~2340 rpm (HS table)
DEFAULT_PUMP_CODE = 90  # 3000 rpm in the H2S table


def _clamp99(x: float) -> int:
    return max(0, min(99, int(round(x))))


def _argb(rgb: tuple[int, int, int]) -> bytes:
    return bytes((255, *rgb))


@dataclass
class AioSettings:
    design: int = 0  # 0-12, built-in screen design
    brightness: int = 100  # 0-100
    rotation: int = 0
    page_seconds: int = 2
    label_rgb: tuple[int, int, int] = (255, 255, 255)
    value_rgb: tuple[int, int, int] = (255, 255, 255)
    unit_rgb: tuple[int, int, int] = (255, 255, 255)
    show_cpu_temp: bool = True
    show_cpu_load: bool = True
    show_gpu_temp: bool = True
    show_gpu_load: bool = True
    show_fan_speed: bool = False
    show_pump_temp: bool = True
    pump_code: int = DEFAULT_PUMP_CODE

    def __post_init__(self) -> None:
        if not 0 <= self.design <= 12:
            raise ValueError("design must be 0..12")
        if not 0 <= self.brightness <= 100:
            raise ValueError("brightness must be 0..100")
        if not 0 <= self.pump_code <= MAX_SAFE_PUMP_CODE:
            raise ValueError(f"pump_code must be 0..{MAX_SAFE_PUMP_CODE} (fast speeds only)")


def aio_param(s: AioSettings, cpu_temp=0.0, cpu_load=0.0, gpu_temp=0.0, gpu_load=0.0, fan_rpm=0) -> bytes:
    """The 32-byte block, laid out like ``RFController.SetAioParams``."""
    fan = max(0, min(0xFFFF, int(fan_rpm)))
    b = bytes((
        _clamp99(cpu_temp), _clamp99(cpu_load), _clamp99(gpu_temp), _clamp99(gpu_load),
        fan >> 8, fan & 0xFF,
        max(1, min(255, s.page_seconds)),
        int(s.show_pump_temp), int(s.show_cpu_temp), int(s.show_cpu_load),
        int(s.show_gpu_temp), int(s.show_gpu_load), int(s.show_fan_speed),
    )) + _argb(s.label_rgb) + _argb(s.value_rgb) + _argb(s.unit_rgb) + bytes((
        s.brightness, 1, s.design,
        s.pump_code >> 8, s.pump_code & 0xFF,
        s.rotation & 0xFF, 0,
    ))
    assert len(b) == 32
    return b


def aio_payload(device_mac: bytes, master_mac: bytes, rx_type: int, channel: int, param: bytes) -> bytes:
    if len(param) != 32:
        raise ValueError("aio_param must be 32 bytes")
    p = bytearray(RF_PAYLOAD_LEN)
    p[0], p[1] = RF_CMD, RF_SUB_AIO
    p[2:8] = device_mac
    p[8:14] = master_mac
    p[14] = rx_type
    p[15] = channel
    p[AIO_OFFSET : AIO_OFFSET + 32] = param
    return bytes(p)


def pump_code_of(rf_payload: bytes) -> int:
    return (rf_payload[PUMP_CODE_RF] << 8) | rf_payload[PUMP_CODE_RF + 1]
