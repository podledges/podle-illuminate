"""Frame loops <-> compressed effects, plus L-Connect ``.effect`` file I/O.

A loop is a ``uint8`` array shaped ``[frames, leds, 3]`` (RGB). Brightness is
baked into the values; the device applies no scaling of its own.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import yuz
from .packets import MAX_COMPRESSED_LEN


@dataclass(frozen=True)
class Effect:
    effect_index: bytes
    total_frame: int
    led_num: int
    interval_ms: float
    compressed: bytes

    def frames(self) -> np.ndarray:
        raw = yuz.decode(self.compressed, self.total_frame * self.led_num * 3)
        return np.frombuffer(raw, dtype=np.uint8).reshape(self.total_frame, self.led_num, 3)


QUANTIZE_BITS = 6  # colour depth a loop is rendered at
MIN_QUANTIZE_BITS = 4  # the lowest depth `fit_loop` will fall back to; below it, nothing is sent


def quantize_(loop: np.ndarray, bits: int = QUANTIZE_BITS) -> np.ndarray:
    """Drop low colour bits in place. Smooth 300-frame loops shrink ~7x, which
    keeps the biggest devices under the 12 KB upload limit."""
    if not 1 <= bits <= 8:
        raise ValueError("bits must be 1..8")
    np.bitwise_and(loop, (0xFF << (8 - bits)) & 0xFF, out=loop)
    return loop


def compress_loop(loop: np.ndarray) -> bytes:
    if loop.dtype != np.uint8 or loop.ndim != 3 or loop.shape[2] != 3:
        raise ValueError("loop must be uint8 [frames, leds, 3]")
    data = yuz.encode(np.ascontiguousarray(loop).tobytes())
    if len(data) > MAX_COMPRESSED_LEN:
        raise ValueError(
            f"loop compresses to {len(data)} bytes (limit {MAX_COMPRESSED_LEN}); use fewer frames or smoother motion"
        )
    return data


def fit_loop(
    loop: np.ndarray, bits: int = QUANTIZE_BITS, min_bits: int = MIN_QUANTIZE_BITS
) -> tuple[bytes, int]:
    """Compress `loop`, dropping colour bits in place until it fits the device cap.

    The codec only packs repeats, and a ring-wide gradient repeats nothing: the 174-LED GPU Strimer
    holds roughly half a byte per LED per frame, so a detailed theme can overflow the cap there while
    the same loop fits every smaller device with room to spare. Coarser colour buys that back by
    making neighbouring LEDs land on the same value, and costs only depth - the motion, the frame
    rate and the loop's seam all stay as rendered. Returns the compressed bytes and the depth used.

    This re-applies `bits` itself, so the result does not depend on what the loop buffer quantised to.
    """
    if loop.dtype != np.uint8 or loop.ndim != 3 or loop.shape[2] != 3:
        raise ValueError("loop must be uint8 [frames, leds, 3]")
    if not 1 <= min_bits <= bits <= 8:
        raise ValueError("bits must satisfy 1 <= min_bits <= bits <= 8")
    data = b""
    for b in range(bits, min_bits - 1, -1):
        quantize_(loop, b)
        data = yuz.encode(np.ascontiguousarray(loop).tobytes())
        if len(data) <= MAX_COMPRESSED_LEN:
            return data, b
    raise ValueError(
        f"loop still compresses to {len(data)} bytes at {min_bits}-bit colour "
        f"(limit {MAX_COMPRESSED_LEN}); use fewer frames or smoother motion"
    )


def from_loop(loop: np.ndarray, interval_ms: float, effect_index: bytes) -> Effect:
    frames, leds, _ = loop.shape
    return Effect(effect_index, frames, leds, float(interval_ms), compress_loop(loop))


def load_effect_file(path: str | Path) -> Effect:
    """Read an L-Connect ``slv3\\config\\<mac>.effect`` file."""
    j = json.loads(Path(path).read_text(encoding="utf-8"))
    return Effect(
        effect_index=base64.b64decode(j["effect_index"]),
        total_frame=int(j["total_frame"]),
        led_num=int(j["led_num"]),
        interval_ms=float(j["interval"]),
        compressed=base64.b64decode(j["data"]),
    )
