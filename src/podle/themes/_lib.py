"""Helpers for themes. They compute in float32 scratch buffers and write uint8 into `out` in place.

Scratch buffers are allocated once per (key, size) on first use and reused after that.
Rendering is single-threaded, so sharing them between devices is safe.
"""

from __future__ import annotations

import math

import numpy as np

TAU = 2.0 * math.pi
_scratch: dict[tuple, np.ndarray] = {}


def scratch(key: str, n: int, channels: int = 0) -> np.ndarray:
    """A reusable float32 array of shape [n] (or [n, channels]). Contents are garbage."""
    k = (key, n, channels)
    a = _scratch.get(k)
    if a is None:
        a = _scratch[k] = np.empty((n, channels) if channels else n, np.float32)
    return a


def wave(x: np.ndarray, out: np.ndarray) -> np.ndarray:
    """out = 0.5 + 0.5*cos(2π·x): 1 at whole turns, 0 at half turns. `out` may be `x`."""
    np.multiply(x, TAU, out=out)
    np.cos(out, out=out)
    out *= 0.5
    out += 0.5
    return out


def wrap_dist(pos: np.ndarray, center: float, out: np.ndarray) -> np.ndarray:
    """Distance from `center` around a loop of length 1, in [0, 0.5]."""
    np.subtract(pos, center - 0.5, out=out)
    np.mod(out, 1.0, out=out)
    out -= 0.5
    np.abs(out, out=out)
    return out


def bump(dist: np.ndarray, width: float, out: np.ndarray) -> np.ndarray:
    """Smooth 1→0 falloff: (1 - dist/width)² clipped at 0. `out` may be `dist`."""
    np.divide(dist, width, out=out)
    np.subtract(1.0, out, out=out)
    np.clip(out, 0.0, 1.0, out=out)
    np.square(out, out=out)
    return out


def lerp(f: np.ndarray, a: np.ndarray, b: np.ndarray, m: np.ndarray) -> np.ndarray:
    """f[n,3] = a + (b - a)·m[n], for colours a, b."""
    np.multiply(m[:, None], b - a, out=f)
    f += a
    return f


def blend(f: np.ndarray, c: np.ndarray, m: np.ndarray) -> np.ndarray:
    """f[n,3] moves toward colour c by m[n] (0 = unchanged, 1 = c)."""
    tmp = scratch("blend", len(f), 3)
    np.subtract(c, f, out=tmp)
    tmp *= m[:, None]
    f += tmp
    return f


def emit(out: np.ndarray, f: np.ndarray, gain) -> None:
    """out (uint8) = f·gain, clipped to 0..255. gain is a scalar or a per-LED [n] array."""
    if isinstance(gain, np.ndarray):
        f *= gain[:, None]
    else:
        f *= gain
    np.clip(f, 0.0, 255.0, out=f)
    np.copyto(out, f, casting="unsafe")


def mix(out: np.ndarray, a: np.ndarray, b: np.ndarray, m: np.ndarray, gain) -> None:
    """out = lerp(a, b, m)·gain."""
    f = scratch("mix", len(out), 3)
    emit(out, lerp(f, a, b, m), gain)


def fill(out: np.ndarray, color: np.ndarray, gain: float) -> None:
    f = scratch("mix", len(out), 3)
    f[:] = color
    emit(out, f, gain)
