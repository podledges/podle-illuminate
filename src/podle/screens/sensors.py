"""The PC readings the fan screens and the default cooler screen show: CPU and GPU temperature and load, each fresh or missing.

Every reading is a float or `None`. `None` means we have no trustworthy value right now and the
screen says "n/a" (a fan screen) or leaves that page out (the cooler); it is never replaced by a zero, a cached settings file, or a guess.

* GPU temperature and load: NVIDIA's NVML (`nvml.dll`, shipped with the driver; standard user).
* CPU load: `psutil`, when it is installed.
* CPU temperature: no standard-user source on this PC gives the real Tctl/Tdie
  (`data/illuminate-full-control-plan/report.md` in the plan, "CPU temperature without a login
  prompt"), so it stays `None` until a trusted sensor feed exists. Thermal-zone and ACPI values are
  not substituted for it. AMD's own driver library (ADL) marks its CPU temperature sensor as unsupported
  here and reports only the integrated GPU and SoC, which sit on another die.

`Sensors` polls on its own thread at a fixed rate and never blocks a reader; a reading older than
`STALE_S` reads as `None`.
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from pathlib import Path
from typing import Callable

KEYS = ("cpu_temp", "cpu_load", "gpu_temp", "gpu_load")
STALE_S = 3.0
CPU_WINDOW_S = 0.5  # CPU load measured over less than this is noise, usually a false 0
NVML_DLL = Path(r"C:\Windows\System32\nvml.dll")
NVML_SUCCESS = 0
NVML_TEMPERATURE_GPU = 0


class _Utilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class Nvml:
    """GPU 0's core temperature and utilisation through NVML. Raises OSError if NVML is unusable."""

    def __init__(self, lib=None):
        if lib is None:
            if sys.platform != "win32" or not NVML_DLL.is_file():
                raise OSError("NVML not available")
            lib = ctypes.CDLL(str(NVML_DLL))
        self._lib = lib
        if lib.nvmlInit_v2() != NVML_SUCCESS:
            raise OSError("nvmlInit failed")
        self._handle = ctypes.c_void_p()
        if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(self._handle)) != NVML_SUCCESS:
            lib.nvmlShutdown()
            raise OSError("no NVIDIA GPU 0")
        self._temp = ctypes.c_uint()
        self._util = _Utilization()

    def read(self) -> tuple[float | None, float | None]:
        lib, h = self._lib, self._handle
        temp = load = None
        if lib.nvmlDeviceGetTemperature(h, NVML_TEMPERATURE_GPU, ctypes.byref(self._temp)) == NVML_SUCCESS:
            temp = float(self._temp.value)
        if lib.nvmlDeviceGetUtilizationRates(h, ctypes.byref(self._util)) == NVML_SUCCESS:
            load = float(self._util.gpu)
        return temp, load

    def close(self) -> None:
        if self._lib is not None:
            self._lib.nvmlShutdown()
            self._lib = None


def _psutil_cpu_load() -> Callable[[], float | None] | None:
    try:
        import psutil
    except ImportError:
        return None
    psutil.cpu_percent(None)  # primes the counter; the next call measures since now
    ready = time.monotonic() + CPU_WINDOW_S

    def read() -> float | None:
        return float(psutil.cpu_percent(None)) if time.monotonic() >= ready else None

    return read


def _valid(value, low: float, high: float) -> float | None:
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and low <= v <= high else None


class Sensors:
    """Polls the readers once a second on a background thread. `read()` never blocks."""

    def __init__(
        self,
        *,
        gpu: Callable[[], object] | None = Nvml,
        cpu_load: Callable[[], Callable[[], float | None] | None] | None = _psutil_cpu_load,
        cpu_temp: Callable[[], float | None] | None = None,
        interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._gpu_factory, self._cpu_load_factory, self._cpu_temp = gpu, cpu_load, cpu_temp
        self.interval, self._clock = interval, clock
        self._values: dict[str, float | None] = dict.fromkeys(KEYS)
        self._at: dict[str, float] = dict.fromkeys(KEYS, -math.inf)
        self._gpu = None
        self._cpu_load = None
        self.notes: list[str] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        if self._gpu_factory is not None:
            try:
                self._gpu = self._gpu_factory()
            except Exception as e:  # NVML missing, old driver, no GPU
                self.notes.append(f"GPU readings unavailable: {e}")
        if self._cpu_load_factory is not None:
            self._cpu_load = self._cpu_load_factory()
            if self._cpu_load is None:
                self.notes.append("CPU load unavailable: psutil is not installed")
        if self._cpu_temp is None:
            self.notes.append("CPU temperature unavailable: no trusted Tctl/Tdie source on this PC")
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="podle-screen-sensors", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._gpu is not None and hasattr(self._gpu, "close"):
            self._gpu.close()
        self._gpu = None

    def poll(self) -> None:
        """One sample of every reader. A reader that fails leaves its value to go stale."""
        now = self._clock()

        def put(key, value, low, high):
            v = _valid(value, low, high)
            if v is not None:
                self._values[key], self._at[key] = v, now

        if self._gpu is not None:
            try:
                temp, load = self._gpu.read()
                put("gpu_temp", temp, 0, 150)
                put("gpu_load", load, 0, 100)
            except Exception:
                pass
        if self._cpu_load is not None:
            try:
                put("cpu_load", self._cpu_load(), 0, 100)
            except Exception:
                pass
        if self._cpu_temp is not None:
            try:
                put("cpu_temp", self._cpu_temp(), 0, 150)
            except Exception:
                pass

    def read(self) -> dict[str, float | None]:
        """The latest readings; anything older than STALE_S is None."""
        now = self._clock()
        return {k: (self._values[k] if now - self._at[k] <= STALE_S else None) for k in KEYS}

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll()
            self._stop.wait(self.interval)
