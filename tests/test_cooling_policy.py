"""The cooling policy under a fake monotonic clock. Pure: nothing here opens a device or sends."""

import dataclasses
import itertools
import math

import pytest

from podle.cooling.policy import (
    FULL_DUTY,
    PUMP_FULL,
    CoolingConfig,
    CoolingPolicy,
    FanTarget,
    Limits,
    PumpTarget,
    Sample,
    Timestamped,
    fan_curve,
    pump_level,
)

REAR, SIDE, BOTTOM, PUMP = "rear fans", "side fans", "bottom fans", "HS II S1"
FANS = ((REAR, 2), (SIDE, 2), (BOTTOM, 3))
ALL = frozenset({REAR, SIDE, BOTTOM, PUMP})


def config(mode="curve", floor=204, pump_curve=True, **kw):
    fans = tuple(FanTarget(name, n, floor, kw.pop(f"min_rpm_{name.split()[0]}", None)) for name, n in FANS)
    return CoolingConfig(mode=mode, fans=fans, pump=PumpTarget(PUMP), pump_curve=pump_curve, **kw)


class Rig:
    """A fake clock plus sensors: each ``tick`` advances one second and samples fresh readings."""

    def __init__(self, cfg=None):
        self.policy = CoolingPolicy(cfg or config())
        self.t = 0.0
        self.cpu, self.water, self.rpm, self.pump_rpm = 45.0, 31.0, 1500.0, 3180.0
        self.last = None

    def sample(self, **over):
        t = over.pop("at", self.t)
        fresh = over.pop("fresh_at", t)
        tach = {name: tuple(Timestamped(self.rpm, fresh) for _ in range(n)) for name, n in FANS}
        tach[PUMP] = (Timestamped(self.pump_rpm, fresh),)
        s = Sample(at=t, cpu=Timestamped(self.cpu, fresh), water=Timestamped(self.water, fresh),
                   tach=tach, verified=ALL)
        return dataclasses.replace(s, **over)

    def tick(self, dt=1.0, **over):
        self.t += dt
        self.last = self.policy.step(self.sample(**over))
        return self.last

    def run(self, seconds, **over):
        for _ in range(int(seconds)):
            self.tick(**over)
        return self.last

    def duty(self, name=REAR):
        return self.last.fans[name]


def settled(cpu=45.0, water=31.0, **cfg):
    r = Rig(config(**cfg))
    r.cpu, r.water = cpu, water
    r.run(3)
    assert r.last.state == "ok"
    return r


# -- the curve ---------------------------------------------------------------------------

@pytest.mark.parametrize("cpu,counts", [(30, 204), (50, 204), (65, 230), (75, 255), (95, 255)])
def test_candidate_curve_points_round_up_to_counts(cpu, counts):
    assert fan_curve(cpu) == counts


def test_curve_is_linear_between_points_and_rounds_up():
    assert fan_curve(57.5) == math.ceil(85 * 2.55)  # halfway 80 -> 90 %
    assert all(fan_curve(t / 10) <= fan_curve(t / 10 + 0.1) for t in range(300, 900))


@pytest.mark.parametrize("cpu,water,level", [
    (40, 30, 2), (59.9, 32.9, 2), (60, 30, 1), (40, 33, 1), (65, 30, 0), (40, 34, 0), (70, 35, 0),
])
def test_pump_curve_faster_request_wins(cpu, water, level):
    assert pump_level(cpu, water) == level


# -- defaults and immutability --------------------------------------------------------------

def test_disabled_by_default_and_writes_nothing():
    p = CoolingPolicy()
    d = p.step(Sample(at=0.0))
    assert d.state == "disabled" and not d.writes
    assert CoolingConfig().mode == "disabled"


def test_disabled_writes_nothing_even_with_targets_and_a_hot_cpu():
    r = Rig(config(mode="disabled"))
    r.cpu = 95
    d = r.run(5)
    assert d.state == "disabled" and not d.writes and d.pump is None


def test_floors_default_to_full_and_cannot_go_below_the_curve():
    assert FanTarget(REAR, 2).floor == FULL_DUTY
    with pytest.raises(ValueError):
        FanTarget(REAR, 2, floor=150)
    with pytest.raises(ValueError):
        FanTarget(REAR, 2, floor=256)


@pytest.mark.parametrize("field,value", [
    ("stale_s", 5.0), ("hysteresis_c", 1.0), ("hold_s", 5.0), ("descent_per_s", 20), ("warmup_samples", 1),
    ("period_s", 2.0), ("max_step_gap_s", 10.0), ("low_rpm_s", 30.0),
])
def test_limits_only_tighten(field, value):
    with pytest.raises(ValueError):
        Limits(**{field: value})


def test_limits_and_config_are_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Limits().hold_s = 1.0
    with pytest.raises(dataclasses.FrozenInstanceError):
        config().mode = "disabled"


def test_bad_configs_are_refused():
    with pytest.raises(ValueError):
        CoolingConfig(mode="turbo")
    with pytest.raises(ValueError):
        CoolingConfig(mode="curve", pump_curve=True)
    with pytest.raises(ValueError):
        CoolingConfig(mode="curve", fans=(FanTarget(REAR, 2), FanTarget(REAR, 3)))


# -- fixed full and warm-up -------------------------------------------------------------------

def test_fixed_full_is_255_and_pump_code_0_whatever_the_temperature():
    r = Rig(config(mode="fixed-full"))
    r.cpu, r.water = 30, 25
    d = r.run(60)
    assert d.state == "ok"
    assert all(v == FULL_DUTY for v in d.fans.values()) and d.pump == PUMP_FULL


@pytest.mark.parametrize("over", [
    {"cpu": None},
    {"cpu": Timestamped(math.nan, 0)},
    {"cpu": None, "sensor_faults": ("missing:cpu",)},
])
def test_fixed_full_needs_no_cpu_temperature(over):
    d = Rig(config(mode="fixed-full")).run(5, **over)
    assert d.state == "ok" and d.faults == ()
    assert_full(d)


def test_fixed_full_still_faults_on_what_it_does_depend_on():
    r = Rig(config(mode="fixed-full"))
    r.run(5)
    d = r.tick(water=None)
    assert d.state == "fault" and "missing:water" in d.faults
    assert_full(d)
    assert r.tick(verified=ALL - {BOTTOM}).fans[BOTTOM] is None
    assert not r.tick(owner=False).writes


def test_nothing_drops_before_three_valid_samples():
    r = Rig()
    r.cpu, r.water = 30, 25
    for i in range(2):
        d = r.tick()
        assert d.state == "warming" and set(d.fans.values()) == {FULL_DUTY} and d.pump == PUMP_FULL
    assert r.tick().state == "ok"


def test_with_floors_unqualified_the_curve_never_drops_below_255():
    r = settled(cpu=30, water=25, floor=255, pump_curve=False)
    d = r.run(120)
    assert set(d.fans.values()) == {FULL_DUTY} and d.pump == PUMP_FULL


# -- increases, hysteresis and descent ---------------------------------------------------------

def test_increase_is_immediate():
    r = settled(cpu=30)
    r.run(40)
    assert r.duty() == 204
    r.cpu = 75
    assert r.tick().fans[REAR] == 255


def test_decrease_waits_15_s_then_falls_at_most_5_counts_a_second():
    r = settled(cpu=75)
    assert r.duty() == 255
    r.cpu = 50
    seen = [r.tick().fans[REAR] for _ in range(40)]
    first_drop = next(i for i, v in enumerate(seen) if v < 255)
    assert first_drop >= 15
    steps = [a - b for a, b in itertools.pairwise(seen)]
    assert max(steps) <= 5 and min(steps) >= 0
    assert seen[-1] == fan_curve(53)  # lands on the down curve, 3 C above the temperature


def test_a_swing_inside_the_hysteresis_band_never_moves_the_duty():
    r = settled(cpu=65)
    r.run(60)
    settled_duty = r.duty()
    assert settled_duty == fan_curve(68)
    seen = []
    for i in range(120):
        r.cpu = 66.0 if i % 2 else 64.0  # 2 C peak to peak, under the 3 C band
        seen.append(r.tick().fans[REAR])
    assert max(seen) <= settled_duty  # never raised
    assert len(set(seen[30:])) == 1  # and, after at most one adjustment, never moved again


def test_a_bounce_back_up_restarts_the_hold():
    r = settled(cpu=75)
    r.cpu = 50
    r.run(10)
    r.cpu = 75
    r.tick()
    r.cpu = 50
    seen = [r.tick().fans[REAR] for _ in range(14)]
    assert set(seen) == {255}


def test_pump_curve_steps_down_one_level_per_hold_and_up_at_once():
    r = settled(cpu=70, water=35)
    assert r.last.pump == 0
    r.cpu, r.water = 40, 29
    codes = [r.tick().pump for _ in range(40)]
    assert codes[:15] == [0] * 15
    assert 45 in codes and codes[-1] == 90
    assert codes.index(90) - codes.index(45) >= 15
    r.water = 34
    assert r.tick().pump == 0


def test_without_the_pump_curve_the_pump_stays_at_full():
    r = settled(cpu=30, water=25, pump_curve=False)
    assert r.run(60).pump == PUMP_FULL


# -- the fault latch ------------------------------------------------------------------------

def at_rest():
    r = settled(cpu=40, water=29)
    r.run(60)
    assert r.duty() == 204 and r.last.pump == 90
    return r


def assert_full(d):
    assert set(d.fans.values()) == {FULL_DUTY} and d.pump == PUMP_FULL


@pytest.mark.parametrize("over,fault", [
    ({"cpu": None}, "missing:cpu"),
    ({"water": None}, "missing:water"),
    ({"cpu": Timestamped(math.nan, 0)}, "nonfinite:cpu"),
    ({"cpu": Timestamped(400.0, 0)}, "impossible:cpu"),
    ({"water": Timestamped(-5.0, 0)}, "impossible:water"),
    ({"tach": {}}, "missing:tach:rear fans"),
    ({"write_error": "timeout"}, "write-error"),
    ({"resumed": True}, "resume"),
    ({"sensor_faults": ("frozen:cpu",)}, "frozen:cpu"),
])
def test_a_bad_input_latches_full_speed_and_cancels_the_descent(over, fault):
    r = at_rest()
    for k in ("cpu", "water"):
        if isinstance(over.get(k), Timestamped):
            over[k] = Timestamped(over[k].value, r.t + 1)
    d = r.tick(**over)
    assert d.state == "fault" and fault in d.faults
    assert_full(d)
    d = r.run(60)  # inputs are good again, but the latch holds
    assert d.state == "fault" and fault in d.faults
    assert_full(d)


def test_stale_inputs_latch_a_fault():
    r = at_rest()
    d = r.tick(fresh_at=r.t + 1 - 3.5)
    assert {"stale:cpu", "stale:water", "stale:tach:rear fans"} <= set(d.faults)
    assert_full(d)


def test_a_reading_from_the_future_is_refused():
    r = at_rest()
    assert "future:cpu" in r.tick(cpu=Timestamped(40.0, r.t + 5)).faults


def test_a_zero_tach_latches_a_fault():
    r = at_rest()
    r.rpm = 0
    d = r.tick()
    assert "zero-tach:rear fans" in d.faults and d.state == "fault"
    assert_full(d)


def test_a_pump_tach_of_zero_latches_a_fault():
    r = at_rest()
    r.pump_rpm = 0
    assert "zero-tach:HS II S1" in r.tick().faults


def test_sustained_low_rpm_against_a_calibrated_band_latches_but_a_blip_does_not():
    cfg = config(min_rpm_rear=1000)
    r = Rig(cfg)
    r.cpu, r.water = 40, 29
    r.run(70)
    r.rpm = 800
    r.run(3)
    r.rpm = 1500
    assert r.tick().state == "ok"
    r.rpm = 800
    d = r.run(6)
    assert "low-rpm:rear fans" in d.faults
    assert_full(d)


def test_a_missed_deadline_latches_a_fault():
    r = at_rest()
    d = r.tick(dt=2.5)
    assert "missed-deadline" in d.faults
    assert_full(d)


def test_time_going_backwards_latches_a_fault():
    r = at_rest()
    d = r.policy.step(r.sample(at=r.t - 1))
    assert "clock" in d.faults
    assert_full(d)


def test_overheat_after_a_descent_goes_straight_back_to_full():
    r = at_rest()
    r.cpu, r.water = 90, 36
    assert_full(r.tick())
    assert r.last.state == "ok"


# -- unverified targets, owners and links ---------------------------------------------------------

def test_a_lost_identity_writes_nothing_to_that_target_and_full_to_the_rest():
    r = at_rest()
    d = r.tick(verified=ALL - {BOTTOM})
    assert d.state == "unverified" and "identity:bottom fans" in d.faults
    assert d.fans[BOTTOM] is None
    assert d.fans[REAR] == FULL_DUTY and d.fans[SIDE] == FULL_DUTY and d.pump == PUMP_FULL
    d = r.run(10)  # verified again, but still not written until a reset
    assert d.fans[BOTTOM] is None and d.state == "unverified"


@pytest.mark.parametrize("over,fault", [({"owner": False}, "competing-owner"),
                                        ({"transport": False}, "transport-lost")])
def test_a_competing_owner_or_lost_link_inhibits_every_write(over, fault):
    r = at_rest()
    d = r.tick(**over)
    assert d.state == "unverified" and fault in d.faults and not d.writes
    d = r.run(30)
    assert d.state == "unverified" and not d.writes


# -- reset ----------------------------------------------------------------------------------

def test_reset_is_refused_until_inputs_are_clean_then_restarts_warm_up():
    r = at_rest()
    r.tick(owner=False)
    assert "competing-owner" in r.policy.reset(r.sample(at=r.t + 1, owner=False))
    assert r.policy.faults
    assert r.policy.reset(r.sample(at=r.t + 1)) == ()
    assert r.policy.faults == ()
    d = r.tick()
    assert d.state == "warming"
    assert_full(d)
    r.run(2)
    assert r.last.state == "ok"
    # Nothing comes down until a fresh 15 s hold has passed.
    assert r.duty() == FULL_DUTY
    r.run(14)
    assert r.duty() == FULL_DUTY
    r.run(30)
    assert r.duty() == 204


def test_reset_on_a_disabled_policy_is_refused():
    assert CoolingPolicy().reset(Sample(at=0.0)) == ("disabled",)


# -- the invariants hold whatever the inputs --------------------------------------------------------

def test_no_sequence_of_inputs_breaks_the_floors_or_the_pump_guard():
    import random

    rng = random.Random(7)
    r = Rig()
    for _ in range(3000):
        r.cpu = rng.uniform(20, 100)
        r.water = rng.uniform(20, 40)
        r.rpm = rng.choice([0, 400, 1500, 2000])
        over = {}
        if rng.random() < 0.02:
            over["resumed"] = True
        if rng.random() < 0.02:
            over["verified"] = ALL - {rng.choice(sorted(ALL))}
        if rng.random() < 0.05:
            r.policy.reset(r.sample(at=r.t + 1))
        d = r.tick(dt=rng.choice([1.0, 1.0, 1.0, 0.5, 2.5]), **over)
        for v in d.fans.values():
            assert v is None or 204 <= v <= 255
        assert d.pump in (None, 0, 45, 90)
        if d.state != "ok":
            assert all(v in (None, FULL_DUTY) for v in d.fans.values()) and d.pump in (None, PUMP_FULL)


def test_a_long_run_with_faults_and_resets_does_not_grow():
    import tracemalloc

    r = Rig()

    def churn(n):
        for i in range(n):
            r.cpu = 40.0 + (i % 50)
            over = {"resumed": True} if i % 97 == 0 else {}
            r.tick(**over)
            if i % 300 == 299:
                r.policy.reset(r.sample(at=r.t + 1))

    churn(3000)  # warm every code path first
    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        churn(6000)
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    grown = sum(s.size_diff for s in after.compare_to(before, "filename") if s.size_diff > 0)
    assert grown < 64 * 1024, f"policy grew {grown} bytes"
