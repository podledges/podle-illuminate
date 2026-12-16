"""Replay a recorded (or synthetic) trace through the cooling policy. Offline only.

A trace is JSON: a policy ``config`` and one ``samples`` row a second, each with host time ``t``
and whatever was newly measured at that time:

    {"name": "...",
     "config": {"mode": "curve", "pump_curve": true,
                "fans": [{"name": "rear fans", "fans": 2}], "pump": {"name": "HS II S1"}},
     "samples": [{"t": 0, "cpu": 45.0, "water": 31, "tach": {"rear fans": [1400, 1800], "HS II S1": [3180]}},
                 {"t": 1, "cpu": 46.0, "verified": ["rear fans"], "owner": true, "transport": true}]}

A key left out of a row means nothing new arrived: the last value is kept with its old timestamp,
so it goes stale exactly as a silent sensor would. CPU values go through ``CpuTempAdapter`` (fed
by ``FakeCpuFeed``), so a CPU that stops publishing is caught there too. ``verified`` defaults to
every target. Every decision is computed up front; the control site only shows them.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

from .policy import (
    CoolingConfig,
    CoolingPolicy,
    Decision,
    FanTarget,
    PumpTarget,
    Sample,
    Timestamped,
)
from .sensors import CpuTempAdapter, FakeCpuFeed

MAX_SAMPLES = 86_400  # a day at one a second: a trace is bounded


def _finite(x: float | None) -> float | None:
    return x if x is None or math.isfinite(x) else None


@dataclass(frozen=True)
class Frame:
    """One replayed second: what was measured and what the policy decided."""

    sample: Sample
    cpu_fault: str | None
    decision: Decision
    pump_name: str | None

    def as_dict(self) -> dict:
        s, d = self.sample, self.decision

        def age(r):
            return None if r is None else _finite(round(s.at - r.at, 3))

        def target(name, kind, key, value):
            tach = s.tach.get(name, ())
            return {"name": name, "kind": kind, key: value, "rpm": [_finite(r.value) for r in tach],
                    "age_s": None if any(age(r) is None for r in tach) else max((age(r) for r in tach), default=None)}

        targets = [target(name, "fans", "duty", duty) for name, duty in d.fans.items()]
        if self.pump_name is not None:
            targets.append(target(self.pump_name, "pump", "code", d.pump))
        return {
            "t": _finite(s.at),
            "state": d.state,
            "faults": list(d.faults),
            "problems": list(d.problems),
            "cpu": {"value": None if s.cpu is None else _finite(s.cpu.value), "age_s": age(s.cpu), "fault": self.cpu_fault},
            "water": {"value": None if s.water is None else _finite(s.water.value), "age_s": age(s.water)},
            "targets": targets,
        }


def config_from_dict(c: dict) -> CoolingConfig:
    fans = tuple(FanTarget(str(f["name"]), int(f["fans"]), int(f.get("floor", 255)),
                           None if f.get("min_rpm") is None else int(f["min_rpm"]))
                 for f in c.get("fans", ()))
    p = c.get("pump")
    pump = None if p is None else PumpTarget(str(p["name"]), None if p.get("min_rpm") is None else int(p["min_rpm"]))
    return CoolingConfig(mode=str(c.get("mode", "disabled")), fans=fans, pump=pump,
                         pump_curve=bool(c.get("pump_curve", False)))


def replay(trace: dict) -> list[Frame]:
    """Run every row of ``trace`` through a fresh policy. A malformed trace raises ``ValueError``."""
    try:
        return _replay(trace)
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"malformed cooling trace: {type(e).__name__}: {e}") from None


def _replay(trace: dict) -> list[Frame]:
    config = config_from_dict(trace.get("config", {}))
    rows = trace.get("samples", [])
    if not isinstance(rows, list) or not rows:
        raise ValueError("a trace needs a non-empty samples list")
    if len(rows) > MAX_SAMPLES:
        raise ValueError(f"a trace holds at most {MAX_SAMPLES} samples")
    policy = CoolingPolicy(config)
    feed = FakeCpuFeed(source="replay", silent=True)
    adapter = CpuTempAdapter(feed)
    water: Timestamped | None = None
    tach: dict[str, tuple[Timestamped, ...]] = {}
    frames = []
    for row in rows:
        at = float(row["t"])
        if row.get("cpu") is not None:
            feed.silent = False
            feed.publish(float(row["cpu"]))
        cpu = adapter.poll(at)
        if row.get("water") is not None:
            water = Timestamped(float(row["water"]), at)
        for name, rpms in (row.get("tach") or {}).items():
            tach[name] = tuple(Timestamped(float(v), at) for v in rpms)
        sample = Sample(
            at=at,
            cpu=cpu.reading,
            water=water,
            tach=dict(tach),
            verified=frozenset(row["verified"]) if "verified" in row else frozenset(config.targets),
            owner=bool(row.get("owner", True)),
            transport=bool(row.get("transport", True)),
            write_error=row.get("write_error"),
            resumed=bool(row.get("resumed", False)),
            sensor_faults=(cpu.fault,) if cpu.fault else (),
        )
        if row.get("reset"):
            policy.reset(sample)
        frames.append(Frame(sample, cpu.fault, policy.step(sample), config.pump.name if config.pump else None))
    return frames


def load_trace(path: Path) -> dict:
    trace = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(trace, dict):
        raise ValueError("a trace is a JSON object")
    return trace


def demo_trace() -> dict:
    """A synthetic two-minute trace over this PC's targets: idle, a load spike, a slow cool-down,
    then a CPU sensor that stops publishing. Tachs roughly follow the decided duty."""
    fans = [("rear fans", 2, 1900), ("side fans", 2, 1900), ("bottom fans", 3, 2300)]
    pump = "HS II S1"
    rows = []
    duty = {name: 255 for name, _, _ in fans}
    for t in range(130):
        if t < 20:
            cpu = 45.0
        elif t < 40:
            cpu = 45.0 + (t - 20) * 1.8  # to 81 C
        elif t < 55:
            cpu = 81.0
        else:
            cpu = max(48.0, 81.0 - (t - 55) * 0.8)
        water = 31.0 + max(0.0, min(4.0, (cpu - 45.0) / 9.0))
        row = {"t": float(t), "water": round(water, 1),
               "tach": {name: [round(top * duty[name] / 255)] * n for name, n, top in fans}}
        row["tach"][pump] = [3180]
        if t < 115:
            row["cpu"] = round(cpu, 1)  # then the sensor goes quiet: the policy must notice
        rows.append(row)
    trace = {
        "name": "demo: load spike, cool-down, then a silent CPU sensor",
        "config": {"mode": "curve", "pump_curve": True,
                   "fans": [{"name": name, "fans": n, "floor": 204} for name, n, _ in fans],
                   "pump": {"name": pump}},
        "samples": rows,
    }
    # Feed the decided duties back into the tachs, so the trace looks like fans following orders.
    for frame, row in zip(replay(trace), rows):
        for name, n, top in fans:
            d = frame.decision.fans.get(name) or 255
            row["tach"][name] = [round(top * d / 255)] * n
    return trace


class ReplayView:
    """What the control site shows: the replayed frame for the current second, looping.

    Read-only and passive: ``as_dict`` picks a precomputed frame by elapsed monotonic time.
    """

    def __init__(self, trace: dict, clock=time.monotonic):
        self.name = str(trace.get("name", "trace"))
        self.frames = replay(trace)
        self._clock = clock
        self._start = clock()

    def as_dict(self) -> dict:
        i = int(self._clock() - self._start) % len(self.frames)
        return {"source": "replay", "trace": self.name, "index": i, "length": len(self.frames),
                **self.frames[i].as_dict()}


def disabled_state() -> dict:
    """``/api/state``'s cooling block when nothing is replayed: L-Connect still owns cooling."""
    return {"source": "none", "state": "disabled"}
