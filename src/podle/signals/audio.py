"""System audio (whatever Windows is playing) via WASAPI loopback.

Publishes the same keys as `fake_audio` plus bands, tempo and silence; see `analysis.py`.
Capture and analysis run on one background thread; read() just returns the shared dict.
If the default output device changes or disappears, the thread reopens it.
"""

from __future__ import annotations

import threading
import time

import numpy as np

from podle.signals.analysis import KEYS, AudioAnalyzer
from podle.signals.base import Signal

HOP = 1024


class SystemAudio(Signal):
    name = "audio"

    def __init__(self) -> None:
        super().__init__()
        self.values.update({k: 0.0 for k in KEYS})
        self.device_name = ""
        self.error = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        import pyaudiowpatch  # noqa: F401  (fail fast with a clear ImportError)

        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="podle-audio", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    # -- capture thread ------------------------------------------------------------
    def _run(self) -> None:
        import pyaudiowpatch as pyaudio

        while not self._stop.is_set():
            pa = pyaudio.PyAudio()
            stream = None
            try:
                dev = pa.get_default_wasapi_loopback()
                rate, ch = int(dev["defaultSampleRate"]), int(dev["maxInputChannels"])
                stream = pa.open(
                    format=pyaudio.paFloat32, channels=ch, rate=rate, input=True,
                    input_device_index=dev["index"], frames_per_buffer=HOP,
                )
                self.device_name, self.error = dev["name"], ""
                analyzer = AudioAnalyzer(rate, HOP)
                analyzer.values = self.values  # write straight into the dict the engine reads
                mono = np.zeros(HOP, np.float32)
                while not self._stop.is_set():
                    if stream.get_read_available() < HOP:
                        # Loopback delivers nothing while Windows plays nothing: treat as silence.
                        time.sleep(HOP / rate / 2)
                        if stream.get_read_available() < HOP:
                            mono[:] = 0.0
                            analyzer.process(mono)
                            continue
                    raw = stream.read(HOP, exception_on_overflow=False)
                    frames = np.frombuffer(raw, np.float32)
                    np.mean(frames.reshape(-1, ch), axis=1, out=mono[: frames.size // ch])
                    analyzer.process(mono[: frames.size // ch])
            except Exception as e:  # device unplugged / switched: back off and reopen
                self.error = f"{type(e).__name__}: {e}"
                self._stop.wait(1.0)
            finally:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
                pa.terminate()
