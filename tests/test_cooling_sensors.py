"""The CPU Tctl/Tdie adapter, fed by a fake producer under a fake clock. No driver, no collector."""

import math

import pytest

from podle.cooling.sensors import CpuTempAdapter, FakeCpuFeed


class Rig:
    def __init__(self, **kw):
        self.feed = FakeCpuFeed()
        self.adapter = CpuTempAdapter(self.feed, **kw)
        self.t = 0.0

    def tick(self, publish=True, value=None, dt=1.0):
        self.t += dt
        if publish:
            self.feed.publish(value)
        return self.adapter.poll(self.t)


def test_a_steadily_publishing_producer_gives_timestamped_readings():
    r = Rig()
    got = r.tick(value=52.5)
    assert got.fault is None and got.reading.value == 52.5 and got.reading.at == r.t
    assert got.source == "fake"
    assert got.as_dict(r.t + 0.5) == {"source": "fake", "value": 52.5, "age_s": 0.5, "fault": None}


def test_reading_time_is_when_the_sequence_last_moved_not_when_it_was_polled():
    r = Rig()
    r.tick(value=50)
    got = r.tick(publish=False, dt=0.5)
    assert got.fault is None and got.reading.at == 1.0


def test_no_reading_yet_is_missing():
    r = Rig()
    r.feed.silent = True
    assert r.tick().fault == "missing:cpu"


@pytest.mark.parametrize("error", [PermissionError("access denied"), OSError("driver rejected"),
                                   ConnectionError("collector not running")])
def test_a_failing_feed_is_missing_not_an_exception(error):
    r = Rig()
    r.feed.error = error
    got = r.tick()
    assert got.fault == "missing:cpu" and got.reading is None


@pytest.mark.parametrize("field,value,fault", [
    ("cpu", "Intel Core i9-14900K", "wrong-cpu:cpu"),
    ("sensor", "CCD1 (Tdie)", "wrong-sensor:cpu"),
    ("sensor", "Core (Tctl/Tdie)", "wrong-sensor:cpu"),
    ("units", "K", "units:cpu"),
    ("valid", False, "invalid:cpu"),
    ("value", math.nan, "invalid:cpu"),
    ("value", math.inf, "invalid:cpu"),
])
def test_the_wrong_chip_sensor_or_unit_is_withheld(field, value, fault):
    r = Rig()
    r.tick()
    setattr(r.feed, field, value)
    got = r.tick()
    assert got.fault == fault and got.reading is None


def test_a_producer_that_stops_publishing_goes_stale():
    r = Rig()
    r.tick()
    for _ in range(3):
        assert r.tick(publish=False).fault is None
    assert r.tick(publish=False, dt=0.5).fault == "stale:cpu"


def test_a_producer_that_never_publishes_after_the_first_value_goes_stale():
    r = Rig()
    r.feed.sequence = 5  # an old value left behind by a producer that has since stopped
    r.tick(publish=False)
    r.tick(publish=False, dt=3.5)
    assert r.adapter.poll(r.t).fault == "stale:cpu"


def test_new_sequence_numbers_over_a_frozen_sample_time_are_frozen():
    r = Rig()
    r.tick()
    for _ in range(5):
        r.feed.sequence += 1  # the producer keeps counting but re-publishes an old sample
        got = r.adapter.poll(r.t + 1)
        r.t += 1
    assert got.fault == "frozen:cpu"


def test_a_steady_value_alone_is_not_a_fault():
    r = Rig()
    for _ in range(120):
        got = r.tick(value=40.0)
    assert got.fault is None


def test_a_producer_restart_is_reported_then_recovers():
    r = Rig()
    for _ in range(5):
        r.tick()
    r.feed.restart()
    assert r.tick().fault == "restart:cpu"
    assert r.tick().fault is None


def test_polling_again_after_a_restart_without_a_publish_is_a_fault_not_an_exception():
    r = Rig()
    for _ in range(3):
        r.tick()
    r.feed.restart()
    assert r.tick().fault == "restart:cpu"
    assert r.tick(publish=False, dt=0.5).fault == "restart:cpu"
    assert r.tick(publish=False, dt=0.5).fault == "restart:cpu"
    assert r.tick().fault is None


def test_a_different_producer_starts_from_scratch():
    r = Rig()
    for _ in range(5):
        r.tick()
    r.feed.source, r.feed.sequence = "another", 1
    got = r.tick()
    assert got.fault is None and got.source == "another"


@pytest.mark.parametrize("kw", [{"stale_s": 5.0}, {"stale_s": 0.0}])
def test_adapter_limits_only_tighten(kw):
    with pytest.raises(ValueError):
        CpuTempAdapter(FakeCpuFeed(), **kw)
