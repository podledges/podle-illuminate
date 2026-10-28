"""ctypes wrapper for L-Connect's native ``yuz.dll`` (tinyuz) compressor.

The wireless devices only accept frame loops compressed with this codec, so we
call the copy that ships with L-Connect rather than reimplementing it.
Signatures come from ``slv3.Util`` (cdecl)::

    uint TuzEnc(byte[] input, int inputLen, byte[] out)
    void TuzDec(byte[] comp, int compLen, int origLen, byte[] out)
"""

from __future__ import annotations

import ctypes
import os
import threading
from pathlib import Path

DEFAULT_DLL = Path(r"C:\Program Files\Lian-Li\L-Connect 3\yuz.dll")

_lock = threading.Lock()
_dll: ctypes.CDLL | None = None


def dll_path() -> Path:
    return Path(os.environ.get("PODLE_YUZ_DLL", DEFAULT_DLL))


def available() -> bool:
    return dll_path().is_file()


def _load() -> ctypes.CDLL:
    global _dll
    with _lock:
        if _dll is None:
            path = dll_path()
            if not path.is_file():
                raise FileNotFoundError(f"yuz.dll not found at {path} (set PODLE_YUZ_DLL)")
            dll = ctypes.CDLL(str(path))
            dll.TuzEnc.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p]
            dll.TuzEnc.restype = ctypes.c_uint
            dll.TuzDec.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_char_p]
            dll.TuzDec.restype = None
            _dll = dll
        return _dll


def encode(raw: bytes) -> bytes:
    """Compress raw ``[frame][led][rgb]`` bytes."""
    dll = _load()
    # L-Connect sizes the output buffer to the input length; leave headroom for
    # incompressible input so the native code can never write past the end.
    out = ctypes.create_string_buffer(len(raw) + len(raw) // 8 + 1024)
    n = dll.TuzEnc(raw, len(raw), out)
    if n == 0 or n > len(out):
        raise RuntimeError(f"TuzEnc failed (returned {n})")
    return out.raw[:n]


def decode(comp: bytes, original_size: int) -> bytes:
    """Decompress to exactly ``original_size`` bytes."""
    dll = _load()
    out = ctypes.create_string_buffer(original_size)
    dll.TuzDec(comp, len(comp), original_size, out)
    return out.raw
