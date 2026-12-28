"""The RX status parser and freshness tracking, driven only by fakes. Nothing here opens USB."""

import math

import pytest

from podle.wireless.fake_rx import (
    CHANNEL,
    MASTER,
    FakeDevice,
    FakeRx,
    encode_record,
    encode_reply,
    this_pc,
)
from podle.wireless.status import (
    Binding,
    ClockTracker,
    StatusError,
    StatusMonitor,
    Topology,
    check_bindings,
    parse_record,
    parse_reply,
    status_request,
)

PUMP = "12:0e:e4:e5:66:e1"
BOTTOM = "78:f3:ae:72:ab:3c"
REAR = "c5:94:53:62:32:e1"


def test_the_status_request_is_what_l_connect_sends_without_fan_sync():
    assert status_request(1) == bytes([0x10, 1]) + bytes(62)
    assert status_request(3)[:4] == bytes([0x10, 3, 0, 0])
    for pages in (0, 4):
        with pytest.raises(ValueError):
            status_request(pages)


def topology(devices=None) -> Topology:
    devices = this_pc() if devices is None else devices
    return Topology(MASTER, CHANNEL, {d.mac: Binding(d.rx_type, d.dev_type) for d in devices})


def reason(exc_info) -> str:
    return exc_info.value.reason


# -- record layout ------------------------------------------------------------------------

def test_record_offsets_match_the_vendor_layout():
    rec = bytearray(42)
    rec[0:6] = bytes.fromhex("120ee4e566e1")
    rec[6:12] = bytes.fromhex("d6137e72ab3c")
    rec[12], rec[13] = 8, 8
    rec[14:18] = (0x01020304).to_bytes(4, "big")
    rec[18], rec[19] = 11, 0
    rec[20:24] = b"\x01\x5f\x1a\x60"
    rec[24:28] = bytes((0, 0, 0, 34))
    rec[28:36] = bytes((0xF5, 0x7E, 0x20, 0x00, 0xA0, 0x00, 0x5C, 0x6C))  # flag nibbles everywhere
    rec[36:40] = bytes((0, 0, 0, 0))
    rec[40], rec[41] = 7, 0x1C
    r = parse_record(bytes(rec))
    assert r.mac == PUMP and r.master_mac == MASTER
    assert (r.channel, r.rx_type, r.dev_type, r.cmd_seq) == (8, 8, 11, 7)
    assert r.clock == 0x01020304 and r.clock_ms == pytest.approx(0x01020304 * 0.625)
    assert r.effect_index == b"\x01\x5f\x1a\x60"
    # Each tach's high byte is masked by 0x0f; the flags stay readable separately.
    assert r.tach == (0x57E, 0, 0, 0xC6C)
    assert r.tach_flags == (0xF0, 0x20, 0xA0, 0x50)
    assert r.sync_line and r.mb_light_sync and r.pwm_line and r.fg
    assert r.rf_version == 0xA0 | 0x05
    # Type 11: coolant is fans_type[3], the pump is the fourth tach.
    assert r.is_pump and r.coolant_c == 34 and r.pump_rpm == 3180


def test_raw_zero_readings_are_kept_not_replaced_by_pwm_100():
    r = parse_record(encode_record(FakeDevice(BOTTOM, rx_type=10, fans=3, tach=(1700, 0, 0, 0))))
    assert r.pwm == (0, 0, 0, 0)  # the vendor would have shown 100 here
    assert r.tach == (1700, 0, 0, 0)


def test_coolant_and_pump_rpm_only_on_a_pump():
    r = parse_record(encode_record(FakeDevice(BOTTOM, rx_type=10, fans=3, fans_type=(20, 20, 20, 40),
                                              tach=(1, 2, 3, 4))))
    assert r.coolant_c is None and r.pump_rpm is None


def test_fan_count_above_ten_means_an_inf_attached_right():
    r = parse_record(encode_record(FakeDevice(BOTTOM, rx_type=10, fans=13)))
    assert r.fans == 3 and r.inf_right_attach
    assert parse_record(encode_record(FakeDevice(BOTTOM, rx_type=10, fans=3))).inf_right_attach is False


def test_record_round_trips_through_the_fake_encoder():
    for d in this_pc():
        r = parse_record(encode_record(d))
        assert (r.mac, r.rx_type, r.dev_type, r.tach, r.pwm, r.fans_type) == (
            d.mac, d.rx_type, d.dev_type, d.tach, d.pwm, d.fans_type)


# -- malformed and truncated replies --------------------------------------------------------

def test_a_reply_of_zeros_is_no_reply():
    with pytest.raises(StatusError) as e:
        parse_reply(bytes(434))
    assert reason(e) == "no-reply"


def test_a_reply_to_another_command_is_refused():
    buf = bytearray(encode_reply(this_pc()))
    buf[0] = 0x11
    with pytest.raises(StatusError) as e:
        parse_reply(bytes(buf))
    assert reason(e) == "command"


@pytest.mark.parametrize("length", [0, 3, 4 + 42 * 6 - 1])
def test_truncated_replies_are_refused(length):
    with pytest.raises(StatusError) as e:
        parse_reply(encode_reply(this_pc())[:length])
    assert reason(e) == "truncated"


def test_truncated_record_is_refused():
    with pytest.raises(StatusError) as e:
        parse_record(encode_record(this_pc()[0])[:41])
    assert reason(e) == "truncated"


def test_a_bad_marker_anywhere_refuses_the_whole_reply():
    buf = bytearray(encode_reply(this_pc()))
    buf[4 + 42 * 3 + 41] = 0x00
    with pytest.raises(StatusError) as e:
        parse_reply(bytes(buf))
    assert reason(e) == "marker" and "record 3" in str(e.value)


def test_a_duplicated_device_refuses_the_whole_reply():
    devs = this_pc()
    with pytest.raises(StatusError) as e:
        parse_reply(encode_reply([*devs[:3], devs[0]]))
    assert reason(e) == "duplicate"


def test_bytes_2_3_carry_either_the_receiver_version_or_the_fan_sync_ratio():
    page = parse_reply(encode_reply(this_pc(), rx_version=16))
    assert page.rx_version == 16 and page.fg_raw is None
    page = parse_reply(encode_reply(this_pc(), rx_version=None))
    assert page.rx_version is None and page.fg_raw == 0


# -- counts and paging -------------------------------------------------------------------

def many(n):
    return [FakeDevice(f"02:00:00:00:00:{i:02x}", rx_type=20 + i) for i in range(n)]


def test_one_page_holds_at_most_ten_records():
    page = parse_reply(encode_reply(many(12), pages=1))
    assert page.count == 12 and len(page.records) == 10
    assert not page.complete and page.pages_needed == 2


def test_a_second_wider_read_returns_the_whole_set():
    page = parse_reply(encode_reply(many(12), pages=2), pages=2)
    assert page.count == 12 and page.complete and len(page.records) == 12


def test_a_count_beyond_the_page_bound_is_not_complete():
    page = parse_reply(encode_reply(many(10), pages=1, count=31))
    assert not page.complete and page.pages_needed == 4


def test_a_count_larger_than_the_records_sent_is_refused():
    # Receiver claims 12 but only 11 real records follow: record 11 is all zeros, so no marker.
    buf = FakeRx(devices=many(11), count_override=12).read_status(2)
    with pytest.raises(StatusError) as e:
        parse_reply(buf, pages=2)
    assert reason(e) == "marker"


def test_zero_devices_is_a_complete_empty_set():
    page = parse_reply(FakeRx(devices=[]).read_status(1))
    assert page.complete and page.records == ()


# -- bindings ------------------------------------------------------------------------------

def test_this_pcs_six_bound_devices_check_out():
    got = check_bindings(parse_reply(FakeRx().read_status(1)), topology())
    assert set(got) == {d.mac for d in this_pc()}
    assert got[PUMP].pump_rpm == 3180 and got[PUMP].coolant_c == 40
    assert got[BOTTOM].tach[:3] == (1694, 1678, 1684)


def test_a_missing_bound_device_is_refused():
    rx = FakeRx(devices=[d for d in this_pc() if d.mac != PUMP])
    with pytest.raises(StatusError) as e:
        check_bindings(parse_reply(rx.read_status(1)), topology())
    assert reason(e) == "missing"


@pytest.mark.parametrize("change,why", [
    ({"master_mac": "01:18:cc:e5:66:e4"}, "wrong-master"),
    ({"channel": 9}, "identity"),
    ({"rx_type": 6}, "identity"),
    ({"dev_type": 10}, "identity"),
])
def test_a_bound_device_with_another_identity_is_refused(change, why):
    rx = FakeRx()
    rx.set(PUMP, **change)
    with pytest.raises(StatusError) as e:
        check_bindings(parse_reply(rx.read_status(1)), topology())
    assert reason(e) == why


def test_an_unexpected_device_on_our_master_is_refused():
    rx = FakeRx(devices=[*this_pc(), FakeDevice("b1:10:dc:62:32:e1", rx_type=11, fans=2)])
    with pytest.raises(StatusError) as e:
        check_bindings(parse_reply(rx.read_status(1)), topology())
    assert reason(e) == "membership"


def test_other_masters_and_their_devices_are_ignored():
    extra = [
        FakeDevice("01:18:cc:e5:66:e4", rx_type=0, dev_type=0xFF, master_mac="00:00:00:00:00:00"),
        FakeDevice("02:aa:bb:cc:dd:ee", rx_type=3, master_mac="01:18:cc:e5:66:e4"),
    ]
    rx = FakeRx(devices=[*this_pc(), *extra])
    assert set(check_bindings(parse_reply(rx.read_status(1)), topology())) == {d.mac for d in this_pc()}


def test_an_incomplete_page_never_passes_the_binding_check():
    page = parse_reply(encode_reply(many(12), pages=1))
    with pytest.raises(StatusError) as e:
        check_bindings(page, topology(many(12)))
    assert reason(e) == "count"


# -- clock freshness -----------------------------------------------------------------------

TICKS_PER_S = 1600  # 1 s / 0.625 ms


def test_fresh_only_after_repeated_clock_progress():
    t = ClockTracker()
    assert t.update(1000, 0.0).state == "warming"
    assert t.update(1000 + TICKS_PER_S, 1.0).state == "warming"
    f = t.update(1000 + 2 * TICKS_PER_S, 2.0)
    assert f.state == "fresh" and f.streak == 2 and f.age_s == 0.0


def test_a_clock_that_stands_still_goes_stale():
    t = ClockTracker()
    for i in range(3):
        t.update(i * TICKS_PER_S, float(i))
    assert t.update(2 * TICKS_PER_S, 4.0).state == "fresh"  # 2 s since the last advance
    f = t.update(2 * TICKS_PER_S, 5.5)
    assert f.state == "stale" and f.age_s == pytest.approx(3.5)


def test_a_clock_that_never_moves_is_stale_not_forever_warming():
    t = ClockTracker()
    for i in range(5):
        f = t.update(777, float(i))
    assert f.state == "stale" and math.isinf(f.age_s)


def test_a_clock_going_backwards_resets_until_it_progresses_again():
    t = ClockTracker()
    for i in range(3):
        t.update(10_000 + i * TICKS_PER_S, float(i))
    assert t.update(5, 3.0).state == "reset"  # the device rebooted
    assert t.update(5 + TICKS_PER_S, 4.0).state == "warming"
    assert t.update(5 + 2 * TICKS_PER_S, 5.0).state == "fresh"


def test_a_32_bit_wrap_is_treated_like_a_reset_not_as_progress():
    t = ClockTracker()
    top = (1 << 32) - TICKS_PER_S
    t.update(top - TICKS_PER_S, 0.0)
    t.update(top, 1.0)
    assert t.update(10, 2.0).state == "reset"


def test_an_implausible_leap_is_not_progress():
    t = ClockTracker()
    t.update(0, 0.0)
    t.update(TICKS_PER_S, 1.0)
    assert t.update(TICKS_PER_S + 60 * TICKS_PER_S, 2.0).state == "reset"  # 60 s of device time in 1 s


def test_one_advance_after_a_stall_is_not_trusted():
    t = ClockTracker()
    for i in range(3):
        t.update(i * TICKS_PER_S, float(i))
    assert t.update(2 * TICKS_PER_S, 2.5).state == "fresh"  # a short pause is tolerated
    for s in range(6, 13):
        assert t.update(2 * TICKS_PER_S, float(s)).state == "stale"
    f = t.update(3 * TICKS_PER_S, 13.0)  # the clock moves again
    assert f.state == "warming" and f.streak == 1
    assert t.update(4 * TICKS_PER_S, 14.0).state == "fresh"


def test_one_advance_after_a_long_gap_between_reads_is_not_trusted():
    t = ClockTracker()
    for i in range(3):
        t.update(i * TICKS_PER_S, float(i))
    f = t.update(12 * TICKS_PER_S, 12.0)  # a plausible jump, but nothing was read for 10 s
    assert f.state == "warming" and f.streak == 1


def test_freshness_decays_without_a_new_read():
    t = ClockTracker()
    for i in range(3):
        t.update(i * TICKS_PER_S, float(i))
    assert t.freshness(4.9).state == "fresh"
    assert t.freshness(5.1).state == "stale"


@pytest.mark.parametrize("clock", [-1, 1 << 32])
def test_tracker_rejects_impossible_clocks(clock):
    with pytest.raises(ValueError):
        ClockTracker().update(clock, 0.0)


def test_tracker_rejects_host_time_going_backwards():
    t = ClockTracker()
    t.update(0, 5.0)
    with pytest.raises(ValueError):
        t.update(TICKS_PER_S, 4.0)


# -- monitor over a fake RX ------------------------------------------------------------------

def sample(mon, rx):
    return mon.observe(parse_reply(rx.read_status(1)), rx.now)


def test_monitor_reports_fresh_readings_after_repeated_progress():
    rx, mon = FakeRx(), StatusMonitor(topology())
    states = []
    for _ in range(3):
        states.append({m: r.freshness.state for m, r in sample(mon, rx).items()})
        rx.advance(1.0)
    assert set(states[0].values()) == {"warming"}
    assert set(states[2].values()) == {"fresh"}


def test_monitor_flags_one_frozen_device_stale_and_keeps_the_rest_fresh():
    rx, mon = FakeRx(), StatusMonitor(topology())
    for _ in range(3):
        sample(mon, rx)
        rx.advance(1.0)
    rx.freeze(PUMP)  # the receiver keeps answering a cached pump record
    for _ in range(5):
        got = sample(mon, rx)
        rx.advance(1.0)
    assert got[PUMP].freshness.state == "stale"
    assert all(r.freshness.fresh for m, r in got.items() if m != PUMP)


def test_monitor_sees_a_device_reboot():
    rx, mon = FakeRx(), StatusMonitor(topology())
    for _ in range(3):
        rx.advance(1.0)
        sample(mon, rx)
    rx.reboot(REAR)
    rx.advance(1.0)
    assert sample(mon, rx)[REAR].freshness.state == "reset"


def test_a_refused_page_leaves_freshness_untouched_and_it_decays():
    rx, mon = FakeRx(), StatusMonitor(topology())
    for _ in range(3):
        sample(mon, rx)
        rx.advance(1.0)
    rx.corrupt = bytes(434)
    with pytest.raises(StatusError):
        sample(mon, rx)
    assert all(f.fresh for f in mon.freshness(rx.now).values())
    assert all(f.state == "stale" for f in mon.freshness(rx.now + 3.5).values())


def test_fake_rx_reads_back_live_tachs_and_coolant():
    rx = FakeRx()
    rx.set(PUMP, tach=(0, 0, 0, 3200), fans_type=(0, 0, 0, 33))
    got = check_bindings(parse_reply(rx.read_status(1)), topology())
    assert got[PUMP].pump_rpm == 3200 and got[PUMP].coolant_c == 33
