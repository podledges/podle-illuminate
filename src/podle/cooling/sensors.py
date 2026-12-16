"""CPU temperature for the cooling policy, through a narrow adapter. Offline only: fed by fakes.

The only reading the policy accepts is the one L-Connect itself uses on this PC:
``AMD Ryzen 7 9800X3D`` / ``CPU (Tctl/Tdie)``, in degrees C (see the full-control plan). Windows
offers no such value to a standard user, so a real feed needs a separately provisioned, read-only
collector that publishes source, units, sequence and sample time. That collector is not part of
this package and nothing here installs, starts or talks to one.

``CpuTempAdapter.poll`` turns whatever a ``CpuTempFeed`` answers into either a timestamped value or
a reason the value is withheld, so the policy never sees a reading it cannot trust:

* ``missing:cpu`` - no reading, or the feed failed (access denied, driver rejected, not running);
* ``wrong-cpu:cpu`` / ``wrong-sensor:cpu`` / ``units:cpu`` - another chip, sensor or unit;
* ``invalid:cpu`` - the producer marked it invalid, or it is not a finite number;
* ``restart:cpu`` - the producer's sequence went backwards (it restarted);
* ``stale:cpu`` - the sequence has not advanced for longer than ``stale_s``;
* ``frozen:cpu`` - the sequence advances but the producer's sample time stands still, or (only when
  ``frozen_value_s`` is set) the value has been bit-identical for that long. The value check is off
  by default: faults latch until an explicit reset, and a coarse feed can sit still at idle.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol

from .policy import Timestamped

EXPECTED_CPU = "AMD Ryzen 7 9800X3D"
EXPECTED_SENSOR = "CPU (Tctl/Tdie)"
EXPECTED_UNITS = "C"


@dataclass(frozen=True)
class SensorReading:
    """What a producer publishes for one sample."""

    source: str  # producer identity, e.g. "librehardwaremonitor-collector"
    cpu: str  # the processor the producer read
    sensor: str  # the sensor's name on that processor
    units: str
    value: float
    sequence: int  # increases by at least one per new sample; restarts at a producer restart
    sample_time: float  # producer's own monotonic seconds when it read the sensor
    valid: bool = True


class CpuTempFeed(Protocol):
    def read(self) -> SensorReading | None:
        """The latest reading, or None. Never blocks; may raise when the feed is unreachable."""
        ...


@dataclass(frozen=True)
class CpuTemp:
    reading: Timestamped | None  # None when withheld
    fault: str | None  # why it was withheld
    source: str | None

    def as_dict(self, now: float) -> dict:
        return {
            "source": self.source,
            "value": None if self.reading is None else self.reading.value,
            "age_s": None if self.reading is None else round(now - self.reading.at, 3),
            "fault": self.fault,
        }


class CpuTempAdapter:
    """Validates one CPU temperature feed. ``poll`` takes host monotonic time, so a fake clock drives it."""

    def __init__(
        self,
        feed: CpuTempFeed,
        cpu: str = EXPECTED_CPU,
        sensor: str = EXPECTED_SENSOR,
        stale_s: float = 3.0,
        frozen_value_s: float | None = None,
    ):
        if not 0 < stale_s <= 3.0:
            raise ValueError("stale_s must be in (0, 3]")
        if frozen_value_s is not None and frozen_value_s <= stale_s:
            raise ValueError("frozen_value_s must exceed stale_s")
        self.feed, self.cpu, self.sensor = feed, cpu, sensor
        self.stale_s, self.frozen_value_s = stale_s, frozen_value_s
        self._seq: int | None = None
        self._source: str | None = None
        self._advanced_at: float | None = None  # host time the sequence last advanced
        self._first_at: float | None = None
        self._sample_time: float | None = None
        self._sample_moved_at: float | None = None  # host time the producer's sample time last moved
        self._value: float | None = None
        self._value_moved_at: float | None = None

    def _restart(self) -> None:
        self._seq = self._advanced_at = self._first_at = None
        self._sample_time = self._sample_moved_at = None
        self._value = self._value_moved_at = None

    def poll(self, now: float) -> CpuTemp:
        try:
            r = self.feed.read()
        except Exception:  # access denied, driver rejected, pipe gone: all mean no reading
            return CpuTemp(None, "missing:cpu", self._source)
        if r is None:
            return CpuTemp(None, "missing:cpu", self._source)
        if self._source is not None and r.source != self._source:
            self._restart()
        self._source = r.source
        if r.cpu != self.cpu:
            return CpuTemp(None, "wrong-cpu:cpu", r.source)
        if r.sensor != self.sensor:
            return CpuTemp(None, "wrong-sensor:cpu", r.source)
        if r.units != EXPECTED_UNITS:
            return CpuTemp(None, "units:cpu", r.source)
        if not r.valid or not math.isfinite(r.value) or not math.isfinite(r.sample_time):
            return CpuTemp(None, "invalid:cpu", r.source)
        if self._first_at is None:
            self._first_at = now
        if self._seq is not None and r.sequence < self._seq:
            self._restart()
            self._first_at = now
            self._seq = r.sequence
            return CpuTemp(None, "restart:cpu", r.source)
        if self._seq is None or r.sequence > self._seq:
            self._seq = r.sequence
            self._advanced_at = now
            if self._sample_time is None or r.sample_time != self._sample_time:
                self._sample_time, self._sample_moved_at = r.sample_time, now
            if self._value is None or r.value != self._value:
                self._value, self._value_moved_at = r.value, now
        since = self._advanced_at if self._advanced_at is not None else self._first_at
        if now - since > self.stale_s:
            return CpuTemp(None, "stale:cpu", r.source)
        if now - self._sample_moved_at > self.stale_s:
            return CpuTemp(None, "frozen:cpu", r.source)  # new sequence numbers over an old sample
        if self.frozen_value_s is not None and now - self._value_moved_at > self.frozen_value_s:
            return CpuTemp(None, "frozen:cpu", r.source)  # Tctl never sits bit-identical this long
        return CpuTemp(Timestamped(r.value, self._advanced_at), None, r.source)


@dataclass
class FakeCpuFeed:
    """A ``CpuTempFeed`` for tests and replays. Set ``value``/``error``, call ``publish`` per sample."""

    value: float = 45.0
    source: str = "fake"
    cpu: str = EXPECTED_CPU
    sensor: str = EXPECTED_SENSOR
    units: str = EXPECTED_UNITS
    valid: bool = True
    sequence: int = 0
    sample_time: float = 0.0
    error: Exception | None = None
    silent: bool = False  # answer None, as a producer that has not published yet

    def publish(self, value: float | None = None, dt: float = 1.0) -> None:
        """One new sample: the sequence and the producer's clock both move."""
        if value is not None:
            self.value = value
        self.sequence += 1
        self.sample_time += dt

    def restart(self) -> None:
        self.sequence, self.sample_time = 0, 0.0

    def read(self) -> SensorReading | None:
        if self.error is not None:
            raise self.error
        if self.silent:
            return None
        return SensorReading(self.source, self.cpu, self.sensor, self.units, self.value,
                             self.sequence, self.sample_time, self.valid)
