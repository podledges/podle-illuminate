"""Pure fan and pump speed policy: it decides, it never sends.

``CoolingPolicy.step`` takes one timestamped ``Sample`` of everything the policy may look at (CPU
Tctl/Tdie, coolant, every tach, which targets were verified, who owns the radio) and returns the
``Decision`` it would make: a fan duty (0..255 counts) per fan group and a pump code, or ``None``
where nothing may be written. Time comes only from the samples, so tests and replays drive it with
a fake monotonic clock. Design and limits: ``docs/cooling.md``.

The rules, from ``data/lcd-pictures-cooling/report.md`` and the full-control plan:

* disabled by default; the first supervised mode is fixed full speed (duty 255, pump code 0), which
  needs no CPU temperature;
* the candidate curve is CPU <= 50 C 80%, 65 C 90%, >= 75 C 100%, linear between, rounded up to
  counts (204 / 230 / 255), and never below each group's floor, which stays 255 until qualified;
* the pump stays at code 0 (3200 rpm) unless its optional curve is enabled: code 90 (3000 rpm),
  code 45 (3100 rpm) at CPU >= 60 C or water >= 33 C, code 0 at CPU >= 65 C or water >= 34 C;
* increases are immediate; a decrease needs 3 C of hysteresis held for 15 s, then falls at most
  5 counts per second (the pump one level per hold);
* any bad input latches a visible fault that cancels every queued decrease and requests full speed,
  but only from targets that are still verified: a target whose identity was lost gets no write at
  all, and a competing owner or lost transport inhibits every write ("unverified"), since guessing a
  slot over an uncertain link could rebind a device. Every latch holds until fresh discovery and an
  explicit ``reset`` with a clean sample, which restarts warm-up rather than lowering anything.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import pairwise

from podle.wireless.aio import MAX_SAFE_PUMP_CODE

FULL_DUTY = 255
FORBIDDEN_DUTIES = frozenset({0, 6})  # 0 stops a fan; 6 is the motherboard-sync sentinel
FAN_CURVE = ((50.0, 80.0), (65.0, 90.0), (75.0, 100.0))  # (CPU C, percent): the candidate curve
MIN_FLOOR = 204  # the curve's lowest request; a floor below it could never take effect

PUMP_FULL = 0  # code 0 is 3200 rpm, full speed, not stop
PUMP_LEVELS = (0, 45, 90)  # codes, fastest first: 3200, 3100, 3000 rpm (H2S table)
PUMP_STEPS = ((65.0, 34.0), (60.0, 33.0))  # (CPU C, water C) at or above which level 0, then 1, is asked

CPU_RANGE = (-20.0, 125.0)
WATER_RANGE = (0.0, 80.0)
RPM_RANGE = (0, 0x0FFF)  # what a status record's 12-bit tach can carry

MODES = ("disabled", "fixed-full", "curve")
STATES = ("disabled", "warming", "ok", "fault", "unverified")

# Faults that mean the owner or the link can no longer be trusted: these inhibit every write.
LINK_FAULTS = ("competing-owner", "transport-lost")

assert all(c <= MAX_SAFE_PUMP_CODE for c in PUMP_LEVELS)


def fan_curve(cpu_c: float) -> int:
    """Candidate duty in counts for a CPU temperature: linear in percent, rounded upward."""
    (t0, p0) = FAN_CURVE[0]
    if cpu_c <= t0:
        pct = p0
    elif cpu_c >= FAN_CURVE[-1][0]:
        pct = FAN_CURVE[-1][1]
    else:
        pct = p0
        for (ta, pa), (tb, pb) in pairwise(FAN_CURVE):
            if ta <= cpu_c <= tb:
                pct = pa + (pb - pa) * (cpu_c - ta) / (tb - ta)
                break
    return min(FULL_DUTY, math.ceil(pct * FULL_DUTY / 100.0 - 1e-9))


def pump_level(cpu_c: float, water_c: float) -> int:
    """Index into ``PUMP_LEVELS`` the optional pump curve asks for; the faster request wins."""
    for level, (cpu_at, water_at) in enumerate(PUMP_STEPS):
        if cpu_c >= cpu_at or water_c >= water_at:
            return level
    return len(PUMP_LEVELS) - 1


@dataclass(frozen=True)
class Limits:
    """Timing and hysteresis. Each may be set only more conservatively than the plan's value."""

    period_s: float = 1.0  # one sample a second
    max_step_gap_s: float = 2.0  # a longer gap is a missed scheduler deadline
    stale_s: float = 3.0  # an input older than this is stale
    warmup_samples: int = 3  # consecutive valid samples before anything may decrease
    hysteresis_c: float = 3.0
    hold_s: float = 15.0  # a lower request must hold this long before a decrease starts
    descent_per_s: int = 5  # counts per second, down only
    low_rpm_s: float = 5.0  # a tach under its calibrated band this long is a fault

    def __post_init__(self) -> None:
        checks = (
            (0 < self.period_s <= 1.0, "period_s must be in (0, 1]"),
            (self.period_s < self.max_step_gap_s <= 2.0, "max_step_gap_s must be in (period_s, 2]"),
            (0 < self.stale_s <= 3.0, "stale_s must be in (0, 3]"),
            (self.warmup_samples >= 3, "warmup_samples must be at least 3"),
            (self.hysteresis_c >= 3.0, "hysteresis_c must be at least 3"),
            (self.hold_s >= 15.0, "hold_s must be at least 15"),
            (1 <= self.descent_per_s <= 5, "descent_per_s must be 1..5"),
            (0 < self.low_rpm_s <= 5.0, "low_rpm_s must be in (0, 5]"),
        )
        for ok, why in checks:
            if not ok:
                raise ValueError(why)


@dataclass(frozen=True)
class FanTarget:
    """One fan group. ``floor`` is its load-qualified minimum duty: 255 until qualified."""

    name: str
    fans: int
    floor: int = FULL_DUTY
    min_rpm: int | None = None  # calibrated lowest healthy tach; None = only a zero is a fault

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("a fan target needs a name")
        if not 1 <= self.fans <= 4:
            raise ValueError(f"{self.name}: fans must be 1..4")
        if not MIN_FLOOR <= self.floor <= FULL_DUTY:
            raise ValueError(f"{self.name}: floor must be {MIN_FLOOR}..{FULL_DUTY}")
        if self.min_rpm is not None and not 0 < self.min_rpm <= RPM_RANGE[1]:
            raise ValueError(f"{self.name}: min_rpm must be 1..{RPM_RANGE[1]}")


@dataclass(frozen=True)
class PumpTarget:
    name: str
    min_rpm: int | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("the pump target needs a name")
        if self.min_rpm is not None and not 0 < self.min_rpm <= RPM_RANGE[1]:
            raise ValueError(f"{self.name}: min_rpm must be 1..{RPM_RANGE[1]}")


@dataclass(frozen=True)
class CoolingConfig:
    mode: str = "disabled"
    fans: tuple[FanTarget, ...] = ()
    pump: PumpTarget | None = None
    pump_curve: bool = False  # the optional pump curve; off keeps the pump at full
    limits: Limits = field(default_factory=Limits)

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        names = [f.name for f in self.fans] + ([self.pump.name] if self.pump else [])
        if len(set(names)) != len(names):
            raise ValueError("target names must be unique")
        if self.pump_curve and self.pump is None:
            raise ValueError("pump_curve needs a pump target")

    @property
    def targets(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.fans) + ((self.pump.name,) if self.pump else ())


@dataclass(frozen=True)
class Timestamped:
    """A value and the host monotonic time it was measured (not when it was read)."""

    value: float
    at: float


@dataclass(frozen=True)
class Sample:
    """Everything one policy step may look at, gathered at host monotonic time ``at``.

    ``tach`` holds one reading per fan of a group (one for the pump), each timestamped with when
    its device clock last advanced, so a cached receiver record shows up as a stale tach.
    ``verified`` names the targets whose identity and route were confirmed for this sample.
    """

    at: float
    cpu: Timestamped | None = None
    water: Timestamped | None = None
    tach: Mapping[str, tuple[Timestamped, ...]] = field(default_factory=dict)
    verified: frozenset[str] = frozenset()
    owner: bool = True  # we are the only RF owner
    transport: bool = True  # the link to the dongle is up
    write_error: str | None = None  # the last write failed
    resumed: bool = False  # the machine came back from sleep since the previous sample
    sensor_faults: tuple[str, ...] = ()  # why a sensor adapter withheld a reading, e.g. "frozen:cpu"


@dataclass(frozen=True)
class Decision:
    at: float
    state: str
    fans: Mapping[str, int | None]  # duty in counts, or None: write nothing to that group
    pump: int | None  # pump code, or None: write nothing to the pump
    faults: tuple[str, ...]  # latched faults, oldest first
    problems: tuple[str, ...]  # what was wrong with this sample

    @property
    def writes(self) -> bool:
        return self.pump is not None or any(v is not None for v in self.fans.values())


class CoolingPolicy:
    def __init__(self, config: CoolingConfig | None = None):
        self.config = config or CoolingConfig()
        c = self.config
        self._last_at: float | None = None
        self._streak = 0
        self._faults: dict[str, None] = {}  # insertion-ordered set
        self._link_lost = False
        self._lost: set[str] = set()  # targets whose identity was lost since the last reset
        self._duty = {f.name: FULL_DUTY for f in c.fans}
        self._below = {f.name: None for f in c.fans}  # when a lower request started holding
        self._low = {name: None for name in c.targets}  # when a tach fell under its band
        self._pump_level = 0
        self._pump_below: float | None = None

    # -- inputs -----------------------------------------------------------------------------
    def _value_problem(self, name: str, r: Timestamped | None, lo: float, hi: float, now: float) -> str | None:
        if r is None:
            return f"missing:{name}"
        if not (math.isfinite(r.value) and math.isfinite(r.at)):
            return f"nonfinite:{name}"
        if not lo <= r.value <= hi:
            return f"impossible:{name}"
        if r.at > now:
            return f"future:{name}"
        if now - r.at > self.config.limits.stale_s:
            return f"stale:{name}"
        return None

    def _problems(self, s: Sample, track: bool) -> list[str]:
        c, lim = self.config, self.config.limits
        out = []
        if not math.isfinite(s.at):
            return ["clock"]
        if self._last_at is not None and track:
            if s.at <= self._last_at:
                out.append("clock")
            elif s.at - self._last_at > lim.max_step_gap_s:
                out.append("missed-deadline")
        if s.resumed:
            out.append("resume")
        if not s.owner:
            out.append("competing-owner")
        if not s.transport:
            out.append("transport-lost")
        if s.write_error:
            out.append("write-error")
        out.extend(f for f in s.sensor_faults if c.mode == "curve" or not f.endswith(":cpu"))
        for name in c.targets:
            if name not in s.verified:
                out.append(f"identity:{name}")
        # Only the curve reads the CPU: holding full speed must not depend on a sensor it never uses.
        if c.mode == "curve" and (s.cpu is not None or not any(f.endswith(":cpu") for f in s.sensor_faults)):
            p = self._value_problem("cpu", s.cpu, *CPU_RANGE, s.at)
            if p:
                out.append(p)
        if c.pump is not None:
            p = self._value_problem("water", s.water, *WATER_RANGE, s.at)
            if p:
                out.append(p)
        expected = [(f.name, f.fans, f.min_rpm) for f in c.fans]
        if c.pump is not None:
            expected.append((c.pump.name, 1, c.pump.min_rpm))
        for name, count, min_rpm in expected:
            readings = s.tach.get(name)
            if readings is None or len(readings) != count:
                out.append(f"missing:tach:{name}")
                continue
            bad = [self._value_problem(f"tach:{name}", r, *RPM_RANGE, s.at) for r in readings]
            bad = [b for b in bad if b]
            if bad:
                out.append(bad[0])
                continue
            if any(r.value == 0 for r in readings):
                out.append(f"zero-tach:{name}")
                continue
            low = min_rpm is not None and any(r.value < min_rpm for r in readings)
            if not track:
                continue
            if not low:
                self._low[name] = None
            elif self._low[name] is None:
                self._low[name] = s.at
            if low and s.at - self._low[name] >= lim.low_rpm_s:
                out.append(f"low-rpm:{name}")
        return out

    # -- control ----------------------------------------------------------------------------
    def step(self, s: Sample) -> Decision:
        c = self.config
        if c.mode == "disabled":
            return Decision(s.at, "disabled", {f.name: None for f in c.fans}, None, (), ())
        problems = self._problems(s, track=True)
        prev = self._last_at
        if prev is None or (math.isfinite(s.at) and s.at > prev):
            self._last_at = s.at
        if problems:
            self._streak = 0
            for p in problems:
                self._faults.setdefault(p, None)
            if any(p in LINK_FAULTS for p in problems):
                self._link_lost = True
            self._lost.update(p.split(":", 1)[1] for p in problems if p.startswith("identity:"))
        else:
            self._streak += 1
        if self._link_lost or self._lost:
            state = "unverified"
        elif self._faults:
            state = "fault"
        elif self._streak < c.limits.warmup_samples:
            state = "warming"
        else:
            state = "ok"

        # Full speed is demanded only from targets verified now and not lost since the last reset;
        # over an uncertain owner or link nothing is written at all.
        writable = set() if self._link_lost else (set(s.verified) & set(c.targets)) - self._lost
        if state != "ok" or c.mode == "fixed-full":
            self._cancel_decreases()
        else:
            self._run_curve(s, s.at - prev if prev is not None else 0.0)
        fans = {f.name: (self._duty[f.name] if f.name in writable else None) for f in c.fans}
        pump = None
        if c.pump is not None and c.pump.name in writable:
            pump = PUMP_LEVELS[self._pump_level]
        d = Decision(s.at, state, fans, pump, tuple(self._faults), tuple(problems))
        _check(d, c)
        return d

    def _cancel_decreases(self) -> None:
        for name in self._duty:
            self._duty[name] = FULL_DUTY
            self._below[name] = None
        self._pump_level = 0
        self._pump_below = None

    def _run_curve(self, s: Sample, dt: float) -> None:
        c, lim = self.config, self.config.limits
        cpu = s.cpu.value
        for f in c.fans:
            now = self._duty[f.name]
            up = max(fan_curve(cpu), f.floor)
            down = max(fan_curve(cpu + lim.hysteresis_c), f.floor)
            if up > now:
                self._duty[f.name], self._below[f.name] = up, None
            elif down < now:
                since = self._below[f.name]
                if since is None:
                    self._below[f.name] = s.at
                elif s.at - since >= lim.hold_s:
                    step = math.floor(lim.descent_per_s * min(dt, lim.period_s) + 1e-9)
                    self._duty[f.name] = max(down, now - step)
            else:
                self._below[f.name] = None
        if c.pump is None:
            return
        if not c.pump_curve:
            self._pump_level, self._pump_below = 0, None
            return
        water = s.water.value
        up = pump_level(cpu, water)
        down = pump_level(cpu + lim.hysteresis_c, water + lim.hysteresis_c)
        if up < self._pump_level:
            self._pump_level, self._pump_below = up, None
        elif down > self._pump_level:
            if self._pump_below is None:
                self._pump_below = s.at
            elif s.at - self._pump_below >= lim.hold_s:
                self._pump_level += 1
                self._pump_below = s.at  # each further level needs its own hold
        else:
            self._pump_below = None

    def reset(self, s: Sample) -> tuple[str, ...]:
        """Clear latched faults after fresh discovery. Returns what still blocks it, () on success.

        Refused unless ``s`` itself is clean: every target verified, sole owner, link up and every
        input fresh. A reset never lowers anything by itself: warm-up starts again from zero.
        """
        if self.config.mode == "disabled":
            return ("disabled",)
        problems = tuple(self._problems(s, track=False))
        if problems:
            return problems
        self._faults.clear()
        self._link_lost = False
        self._lost.clear()
        self._streak = 0
        self._low = {name: None for name in self.config.targets}
        self._cancel_decreases()
        return ()

    @property
    def faults(self) -> tuple[str, ...]:
        return tuple(self._faults)


def _check(d: Decision, c: CoolingConfig) -> None:
    """The invariants no decision may break, whatever the inputs."""
    floors = {f.name: f.floor for f in c.fans}
    for name, duty in d.fans.items():
        if duty is None:
            continue
        if duty in FORBIDDEN_DUTIES or not floors[name] <= duty <= FULL_DUTY:
            raise AssertionError(f"{name}: duty {duty} outside {floors[name]}..{FULL_DUTY}")
        if (d.state != "ok" or c.mode != "curve") and duty != FULL_DUTY:
            raise AssertionError(f"{name}: duty {duty} while {d.state} in {c.mode}")
    if d.pump is not None:
        if d.pump not in PUMP_LEVELS:
            raise AssertionError(f"pump code {d.pump} is not an allowed level")
        if (d.state != "ok" or c.mode != "curve" or not c.pump_curve) and d.pump != PUMP_FULL:
            raise AssertionError(f"pump code {d.pump} while {d.state}")
