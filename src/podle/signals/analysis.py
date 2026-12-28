"""Audio analysis: mono sample blocks in, normalised features out. No I/O, so it is testable.

Features (all floats; 0..1 unless noted):
  level, bass, mid, treble   loudness, auto-gained to the recent peak
  band0..band7               log-spaced bands, 30 Hz - 16 kHz
  onset                      spectral flux, auto-gained
  beat                       1.0 on a detected beat, decaying over ~120 ms
  bpm                        tempo estimate in beats per minute (0 until confident)
  bpm_conf                   0..1 confidence of the tempo estimate
  beat_phase                 how far into the current beat we are, 0..1 (0 = on it), at that tempo
  silent                     1.0 while the input is effectively silent
"""

from __future__ import annotations

import math

import numpy as np

N_BANDS = 8
FFT_SIZE = 2048
BPM_MIN, BPM_MAX = 70.0, 180.0
BAND_KEYS = tuple(f"band{i}" for i in range(N_BANDS))
KEYS = ("level", "bass", "mid", "treble", "onset", "beat", "bpm", "bpm_conf", "beat_phase", "silent") + BAND_KEYS


class _Agc:
    """Peak follower: instant attack, slow release. Maps a positive value into 0..1."""

    def __init__(self, release_s: float, floor: float):
        self.release_s = release_s
        self.floor = floor
        self.peak = floor

    def __call__(self, x: float, dt: float) -> float:
        self.peak = max(x, self.floor, self.peak * math.exp(-dt / self.release_s))
        return min(x / self.peak, 1.0)


class AudioAnalyzer:
    def __init__(self, sample_rate: int, hop: int = 1024, silence_rms: float = 1e-4):
        self.sr = sample_rate
        self.hop = hop
        self.dt = hop / sample_rate
        self.silence_rms = silence_rms
        self.values: dict[str, float] = {k: 0.0 for k in KEYS}

        self._ring = np.zeros(FFT_SIZE, np.float32)
        self._window = np.hanning(FFT_SIZE).astype(np.float32)
        self._windowed = np.zeros(FFT_SIZE, np.float32)
        freqs = np.fft.rfftfreq(FFT_SIZE, 1.0 / sample_rate)
        edges = np.geomspace(30.0, min(16000.0, sample_rate / 2 - 1), N_BANDS + 1)
        self._band_idx = [np.nonzero((freqs >= lo) & (freqs < hi))[0] for lo, hi in zip(edges[:-1], edges[1:])]
        self._bass_idx = np.nonzero((freqs >= 30) & (freqs < 150))[0]
        self._mid_idx = np.nonzero((freqs >= 150) & (freqs < 2000))[0]
        self._treble_idx = np.nonzero(freqs >= 2000)[0]
        self._flux_weight = np.where(freqs < 200, 2.0, 1.0).astype(np.float32)  # kicks drive beats
        self._prev_logmag = np.zeros(freqs.size, np.float32)

        self._agc_level = _Agc(8.0, 1e-3)
        self._agc_bass = _Agc(8.0, 1e-2)
        self._agc_mid = _Agc(8.0, 1e-2)
        self._agc_treble = _Agc(8.0, 1e-2)
        self._agc_bands = [_Agc(8.0, 1e-2) for _ in range(N_BANDS)]
        self._agc_onset = _Agc(4.0, 1e-3)

        # Onset history for beat picking and tempo: ~8 s.
        self._hist_len = int(8.0 / self.dt)
        self._hist = np.zeros(self._hist_len, np.float32)
        self._hist_pos = 0
        self._t = 0.0
        self._last_beat = -1.0
        self._next_tempo = 2.0
        self._bpm_smooth = 0.0

    # -- per-block --------------------------------------------------------------
    def process(self, block: np.ndarray) -> dict[str, float]:
        """Feed one hop of mono float samples (any length; the newest FFT_SIZE are analysed)."""
        n = min(block.size, FFT_SIZE)
        self._ring[:-n] = self._ring[n:]
        self._ring[-n:] = block[-n:]
        self._t += self.dt
        v = self.values
        v["beat_phase"] = (v["beat_phase"] + self.dt * v["bpm"] / 60.0) % 1.0

        rms = float(np.sqrt(np.mean(np.square(block, dtype=np.float32)))) if block.size else 0.0
        if rms < self.silence_rms:
            self._decay(v)
            return v
        v["silent"] = 0.0

        np.multiply(self._ring, self._window, out=self._windowed)
        mag = np.abs(np.fft.rfft(self._windowed)).astype(np.float32)
        power = mag * mag

        v["level"] = self._agc_level(rms, self.dt)
        v["bass"] = self._agc_bass(math.sqrt(float(power[self._bass_idx].mean())), self.dt)
        v["mid"] = self._agc_mid(math.sqrt(float(power[self._mid_idx].mean())), self.dt)
        v["treble"] = self._agc_treble(math.sqrt(float(power[self._treble_idx].mean())), self.dt)
        for key, idx, agc in zip(BAND_KEYS, self._band_idx, self._agc_bands):
            e = math.sqrt(float(power[idx].mean())) if idx.size else 0.0
            v[key] = agc(e, self.dt)

        logmag = np.log1p(mag)
        flux = float(np.sum(np.maximum(logmag - self._prev_logmag, 0.0) * self._flux_weight))
        self._prev_logmag[:] = logmag
        v["onset"] = self._agc_onset(flux, self.dt)
        self._push(flux)
        self._pick_beat(flux, v)

        if self._t >= self._next_tempo:
            self._next_tempo = self._t + 1.0
            self._estimate_tempo(v)
        return v

    # -- internals -------------------------------------------------------------
    def _decay(self, v: dict[str, float]) -> None:
        k = math.exp(-self.dt / 0.25)
        for key in KEYS:
            if key not in ("bpm", "bpm_conf", "beat_phase", "silent"):
                v[key] *= k
        v["beat"] = 0.0 if v["beat"] < 1e-3 else v["beat"]
        v["silent"] = 1.0
        self._push(0.0)

    def _push(self, x: float) -> None:
        self._hist[self._hist_pos] = x
        self._hist_pos = (self._hist_pos + 1) % self._hist_len

    def _pick_beat(self, flux: float, v: dict[str, float]) -> None:
        # Adaptive threshold over the last ~1 s of onset strength.
        n = max(4, int(1.0 / self.dt))
        idx = (self._hist_pos - 1 - np.arange(1, n + 1)) % self._hist_len
        recent = self._hist[idx]
        thresh = float(recent.mean() + 1.5 * recent.std())
        refractory = 60.0 / BPM_MAX * 0.9
        if flux > thresh and flux > 1e-6 and self._t - self._last_beat > refractory:
            self._last_beat = self._t
        v["beat"] = math.exp(-(self._t - self._last_beat) / 0.12) if self._last_beat >= 0 else 0.0

    def _estimate_tempo(self, v: dict[str, float]) -> None:
        env = np.roll(self._hist, -self._hist_pos)  # oldest -> newest
        env = env - env.mean()
        denom = float(np.dot(env, env))
        if denom <= 1e-9:
            return
        lag_min = int(round(60.0 / BPM_MAX / self.dt))
        lag_max = int(round(60.0 / BPM_MIN / self.dt))
        lags = np.arange(lag_min, min(lag_max, env.size - 1) + 1)
        ac = np.array([np.dot(env[:-l], env[l:]) for l in lags], np.float32) / denom
        best = int(np.argmax(ac))
        conf = float(max(ac[best], 0.0))
        # Parabolic interpolation for sub-hop lag precision.
        lag = float(lags[best])
        if 0 < best < ac.size - 1:
            a, b, c = ac[best - 1], ac[best], ac[best + 1]
            d = a - 2 * b + c
            if d < 0:
                lag += 0.5 * (a - c) / d
        bpm = 60.0 / (lag * self.dt)
        if conf > 0.1:
            self._bpm_smooth = bpm if self._bpm_smooth == 0 or abs(bpm - self._bpm_smooth) > 8 else (
                0.7 * self._bpm_smooth + 0.3 * bpm
            )
            v["bpm"] = float(self._bpm_smooth)
            # Which offset, in steps back from the newest block, puts a beat on most of the onsets.
            step = 60.0 / v["bpm"] / self.dt
            back = np.arange(env.size)[::-1]
            turn = np.exp(-back / (2.0 / self.dt) - 2j * np.pi * back / step)  # the last ~2 s count most
            v["beat_phase"] = float(-np.angle(np.dot(env, turn)) / (2 * np.pi)) % 1.0
        v["bpm_conf"] = min(conf * 2.0, 1.0)
