"""Wireless output and LCD packets, end to end with a dry-run transport. Nothing touches USB."""

import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from conftest import stub_encode

from podle.config import load_devices, load_profile
from podle.loop import fit_to_loop
from podle.outputs.wireless import WirelessOutput, WirelessPartialUploadError, WirelessUploadError
from podle.reactions import compose, make_reaction
from podle.themes import build_params, load_theme
from podle.wireless import packets, yuz
from podle.wireless.aio import MAX_SAFE_PUMP_CODE, AioSettings, aio_param, aio_payload, pump_code_of
from podle.wireless.registry import RfDevice
from podle.wireless.transport import DryRunTransport, check_effect_packet

needs_yuz = pytest.mark.skipif(not yuz.available(), reason="yuz.dll not installed")
MASTER = "d6:13:7e:72:ab:3c"


def fake_registry(devices):
    return {
        d.mac.lower(): RfDevice(d.mac.lower(), MASTER, 8, i + 1, d.led_count, d.name, True)
        for i, d in enumerate(devices)
    }


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make_output(profile="sakura-hydroshift", **kw):
    devices = load_devices()
    prof = load_profile(profile)
    theme = load_theme(prof.theme)
    params = build_params(theme, devices, prof.palette, prof.params)
    render = compose(theme.render, [make_reaction(r, devices) for r in prof.reactions])
    t = kw.pop("transport", DryRunTransport())
    clock = Clock()
    kw.setdefault("beats", int(prof.wireless.get("beats", 8)))  # as `illuminate run/serve` does
    kw.setdefault("frames_per_beat", int(prof.wireless.get("frames_per_beat", 6)))
    out = WirelessOutput(
        devices, theme, render, params,
        targets=prof.wireless.get("targets"), lcd=prof.lcd or None,
        rf_devices=fake_registry(devices), transport_factory=lambda: t, clock=clock, **kw,
    )
    return out, t, clock


def wait_idle(out, t, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end and (out._jobs or out._busy.is_set()):
        time.sleep(0.01)


# --- LCD packet ---------------------------------------------------------------

def test_aio_param_layout():
    s = AioSettings(design=3, brightness=70, label_rgb=(255, 158, 216), pump_code=90)
    b = aio_param(s, cpu_temp=150, cpu_load=42.4, gpu_temp=-5, gpu_load=99)
    assert len(b) == 32
    assert b[0:4] == bytes([99, 42, 0, 99])  # clamped like L-Connect
    assert b[13:17] == bytes([255, 255, 158, 216])  # label ARGB
    assert (b[25], b[26], b[27]) == (70, 1, 3)
    assert (b[28] << 8 | b[29]) == 90


def test_aio_settings_reject_slow_pump():
    with pytest.raises(ValueError):
        AioSettings(pump_code=MAX_SAFE_PUMP_CODE + 1)


def test_transport_guard_blocks_slow_pump_lcd_packet():
    payload = bytearray(aio_payload(b"\x01" * 6, b"\x02" * 6, 1, 8, aio_param(AioSettings())))
    payload[46], payload[47] = 0x05, 0xDC  # code 1500 = slowest
    pkt = packets.usb_packets(bytes(payload), 8, 1)[0]
    with pytest.raises(PermissionError, match="pump code"):
        check_effect_packet(pkt)


def test_transport_guard_allows_safe_lcd_packet():
    payload = aio_payload(b"\x01" * 6, b"\x02" * 6, 1, 8, aio_param(AioSettings()))
    assert pump_code_of(payload) == 90
    for pkt in packets.usb_packets(payload, 8, 1):
        check_effect_packet(pkt)


# --- output ------------------------------------------------------------------

def test_targets_select_pump_and_strimers():
    out, _, _ = make_output()
    assert sorted(d.kind for d in out.devices) == ["pump", "strimer", "strimer"]
    assert out.lcd is not None


@pytest.mark.parametrize("refresh_s", [0.0, -1.0, float("nan"), float("inf"), float("-inf")])
def test_refresh_interval_must_be_finite_and_positive(refresh_s):
    with pytest.raises(ValueError, match="refresh_s"):
        make_output(refresh_s=refresh_s)

    out, _, _ = make_output()
    previous = out.refresh_s
    with pytest.raises(ValueError, match="refresh_s"):
        out.prepare_retarget(out.theme, out._looper.render, out.params, refresh_s=refresh_s)
    assert out.refresh_s == previous


def test_first_device_mid_write_is_reported_as_partial(monkeypatch):
    class FailSecondWrite:
        def __init__(self):
            self.writes = []

        def open(self):
            pass

        def write(self, packet):
            self.writes.append(packet)
            if len(self.writes) == 2:
                raise OSError("forced mid-write failure")

        def close(self):
            pass

    transport = FailSecondWrite()
    out, _, _ = make_output(transport=transport)
    device = out.devices[0]
    effect = SimpleNamespace(
        effect_index=b"\x00" * 4,
        total_frame=1,
        led_num=device.led_count,
        interval_ms=100.0,
        compressed=b"effect",
    )
    plan = packets.UploadPlan((packets.Step((b"first", b"second")),))
    monkeypatch.setattr("podle.outputs.wireless.Effect", lambda *args: effect)
    monkeypatch.setattr("podle.outputs.wireless.fit_loop", lambda loop, *a, **kw: (effect.compressed, 6))
    monkeypatch.setattr("podle.outputs.wireless.upload_plan", lambda *args: plan)
    out.open()
    try:
        with pytest.raises(WirelessPartialUploadError) as exc:
            out._upload_devices(
                [device],
                {device.name: out.rf[device.name]},
                0.1,
                {device.name: np.zeros((1, device.led_count, 3), np.uint8)},
                confirmed_switch=True,
            )
    finally:
        out.close()

    message = str(exc.value)
    assert "devices that received the new profile: none" in message
    assert device.name in message
    assert "known to be wrong" in message
    assert transport.writes == [b"first", b"second"]


def test_pre_transmission_device_failure_remains_clean(monkeypatch):
    out, transport, _ = make_output()
    device = out.devices[0]

    def fail_prepare(*args, **kw):
        raise ValueError("forced preparation failure")

    monkeypatch.setattr("podle.outputs.wireless.fit_loop", fail_prepare)
    out.open()
    try:
        with pytest.raises(WirelessUploadError) as exc:
            out._upload_devices(
                [device],
                {device.name: out.rf[device.name]},
                0.1,
                {device.name: np.zeros((1, device.led_count, 3), np.uint8)},
                confirmed_switch=True,
            )
    finally:
        out.close()

    assert not isinstance(exc.value, WirelessPartialUploadError)
    assert "wireless loop was not sent to any of" in str(exc.value)
    assert "forced preparation failure" in str(exc.value)
    assert transport.count == 0, "a loop that cannot be encoded must not send anything"


def test_a_codec_failure_is_a_wireless_upload_error_and_sends_nothing(monkeypatch):
    out, transport, _ = make_output()
    device = out.devices[0]

    def missing_codec(*args, **kw):
        raise FileNotFoundError("yuz.dll")

    monkeypatch.setattr("podle.outputs.wireless.fit_loop", missing_codec)
    out.open()
    try:
        with pytest.raises(WirelessUploadError, match="yuz.dll"):
            out._upload_devices(
                [device],
                {device.name: out.rf[device.name]},
                0.1,
                {device.name: np.zeros((1, device.led_count, 3), np.uint8)},
            )
    finally:
        out.close()

    assert transport.count == 0
    assert out.stats.colour_bits == {}


def test_colour_depth_is_published_only_after_the_upload_completes(monkeypatch):
    out, _, _ = make_output()
    device = out.devices[0]
    loops = {device.name: np.zeros((1, device.led_count, 3), np.uint8)}
    monkeypatch.setattr("podle.outputs.wireless.fit_loop", lambda loop, *a, **kw: (b"effect", 4))

    def fail(*args, **kw):
        raise OSError("usb gone")

    out.open()
    try:
        monkeypatch.setattr(out, "_upload_device", fail)
        with pytest.raises(WirelessUploadError):
            out._upload_devices([device], {device.name: out.rf[device.name]}, 0.1, loops)
        assert out.stats.colour_bits == {}

        monkeypatch.setattr(out, "_upload_device", lambda *a, **kw: None)
        out._upload_devices([device], {device.name: out.rf[device.name]}, 0.1, loops)
        assert out.stats.colour_bits == {device.name: 4}
    finally:
        out.close()


def test_an_oversized_loop_refuses_the_whole_switch_before_anything_is_sent(monkeypatch):
    """The last device decides. Encoding as we upload would switch the earlier ones first and then
    fail, leaving the case split between two profiles with no way to tell by looking."""
    out, transport, _ = make_output()
    devices = out.devices
    loops = {d.name: np.zeros((1, d.led_count, 3), np.uint8) for d in devices}
    too_big = devices[-1].name

    def fit(loop, *a, **kw):
        if loop is loops[too_big]:
            raise ValueError("loop still compresses to 99999 bytes at 4-bit colour")
        return b"effect", 6

    monkeypatch.setattr("podle.outputs.wireless.fit_loop", fit)
    out.open()
    try:
        with pytest.raises(WirelessUploadError) as exc:
            out._upload_devices(devices, out.rf, 0.1, loops, confirmed_switch=True)
    finally:
        out.close()

    assert not isinstance(exc.value, WirelessPartialUploadError)
    assert too_big in str(exc.value) and "does not fit" in str(exc.value)
    assert transport.count == 0


def test_close_waits_for_confirmed_upload(monkeypatch):
    class CloseTrackingTransport(DryRunTransport):
        def __init__(self):
            super().__init__()
            self.closed = threading.Event()

        def close(self):
            super().close()
            self.closed.set()

    transport = CloseTrackingTransport()
    out, _, _ = make_output(transport=transport)
    stub_encode(out)  # this test is about the close handshake, not the codec
    plan = out.prepare_retarget(out.theme, out._looper.render, out.params)
    rendered = out.render_retarget(plan, {})
    upload_started = threading.Event()
    release_upload = threading.Event()
    upload_errors = []

    def upload_device(*args):
        upload_started.set()
        assert release_upload.wait(5)

    def upload():
        try:
            out.upload_retarget(plan, rendered)
        except Exception as error:
            upload_errors.append(error)

    monkeypatch.setattr(out, "_upload_device", upload_device)
    out.open()
    upload_thread = threading.Thread(target=upload)
    close_thread = threading.Thread(target=out.close)
    upload_thread.start()
    assert upload_started.wait(5)
    close_thread.start()
    assert not transport.closed.wait(0.05)
    assert close_thread.is_alive()
    release_upload.set()
    upload_thread.join(5)
    close_thread.join(5)

    assert not upload_thread.is_alive()
    assert not close_thread.is_alive()
    assert not upload_errors
    assert transport.closed.is_set()


@pytest.mark.parametrize("suspended", [False, True])
def test_pause_timeout_restores_previous_suspension(suspended, monkeypatch):
    out, _, _ = make_output()
    if suspended:
        out._suspended.set()
    out._busy.set()
    times = iter([0.0, 6.0])
    monkeypatch.setattr("podle.outputs.wireless.time.perf_counter", lambda: next(times))
    monkeypatch.setattr("podle.outputs.wireless.time.sleep", lambda _: None)

    with pytest.raises(RuntimeError, match="didn't finish"):
        out.pause_for_retarget()

    assert out.suspended is suspended


@needs_yuz
def test_tempo_loop_is_uploaded_to_each_target():
    out, t, clock = make_output()
    out.open()
    try:
        out.bind_signals({"bpm": 128.0, "bpm_conf": 0.8, "silent": 0.0, "level": 0.6, "beat": 0.0})
        frames = {d.name: np.zeros((d.led_count, 3), np.uint8) for d in load_devices()}
        out.send(frames)
        wait_idle(out, t)
    finally:
        out.close()
    assert out.stats.uploads == 1 and not out.stats.errors, list(out.stats.errors)
    assert out.stats.last_bpm == 128.0
    headers = [p for p in t.packets if p[1] == 0 and p[5] == 0x20 and p[4 + 18] == 0]
    macs = {bytes(p[4 + 2 : 4 + 8]).hex(":") for p in headers}
    assert macs == {d.mac.lower() for d in out.devices}
    # loop is exactly `beats` beats long at 128 bpm
    interval_ms = int.from_bytes(headers[0][4 + 32 : 4 + 34], "big") + headers[0][4 + 34] / 100
    frames_n = int.from_bytes(headers[0][4 + 25 : 4 + 27], "big")
    assert frames_n * interval_ms / 1000 == pytest.approx(8 * 60 / 128, abs=0.01)
    assert out.stats.lcd_updates == 1


@needs_yuz
def test_reupload_only_when_due_or_tempo_changes():
    out, t, clock = make_output()
    out.open()
    try:
        sig = {"bpm": 120.0, "bpm_conf": 0.8, "silent": 0.0, "level": 0.5}
        out.bind_signals(sig)
        frames = {}
        out.send(frames); wait_idle(out, t)
        clock.t = 1.0
        out.send(frames); wait_idle(out, t)
        assert out.stats.uploads == 1  # same tempo, not due yet
        sig["bpm"] = 140.0
        out.send(frames); wait_idle(out, t)
        assert out.stats.uploads == 2  # tempo changed
        clock.t = 6.0
        out.send(frames); wait_idle(out, t)
        assert out.stats.uploads == 3  # refresh_s elapsed
    finally:
        out.close()


@needs_yuz
def test_silence_uploads_a_free_running_loop():
    out, t, clock = make_output()
    out.open()
    try:
        out.bind_signals({"bpm": 0.0, "bpm_conf": 0.0, "silent": 1.0, "level": 0.0})
        out.send({}); wait_idle(out, t)
    finally:
        out.close()
    assert out.stats.uploads == 1 and out.stats.last_bpm == 0.0


def test_pink_nebula_free_loop_keeps_the_lamp_breath_and_separate_rates():
    """What the case really plays: the uploaded loop, with every speed rounded to whole cycles.

    Oracle: the Home Assistant "Pink Atmosphere" lamps breathe on a ~14 s cycle, and the theme
    layers (drift, breath, second breath, glints) are meant to run at rates of their own.
    """
    out, _, _ = make_output("pink-nebula")
    fitted = fit_to_loop(out.theme, out.params, out.buf.period)

    assert 13.0 <= 1.0 / fitted["breath"] <= 15.0, f"breath is {1 / fitted['breath']:.2f} s"
    rates = {round(fitted[k], 9) for k in out.theme.LOOP_SPEEDS}
    assert len(rates) >= 4, f"layers collapsed onto {len(rates)} rate(s) in a {out.buf.period:g} s loop"

    loop = out.buf.render(out.theme, fitted, signals={})
    for name, arr in loop.items():
        brightness = arr.reshape(out.buf.frames, -1).mean(axis=1)
        assert np.ptp(brightness) > 2.0, f"{name}: the uploaded loop barely breathes"


def test_retarget_waits_to_settle_before_uploading():
    out, t, clock = make_output()
    out.lcd = None
    out.bind_signals({"silent": 1.0})
    out._tempo_key = ("free",)
    out.retarget(out.theme, out._looper.render, out.params)
    for clock.t in (0.0, 0.2, 0.4):
        out.retarget(out.theme, out._looper.render, out.params)  # quick changes keep pushing it back
        out.send({})
        assert not out._jobs
    clock.t = 0.4 + out.settle_s
    out.send({})
    assert list(out._jobs) == ["loop"]


def test_lcd_updates_never_push_out_a_queued_loop():
    out, t, clock = make_output()
    out.bind_signals({"silent": 1.0})
    out.send({})  # queues the LCD block and a loop (worker not started)
    for clock.t in (1.0, 2.0, 3.0):
        out.send({})  # more LCD blocks
    assert sorted(out._jobs) == ["lcd", "loop"]


def test_unbound_device_is_left_out_and_named():
    """One group L-Connect dropped must not take the rest of the case down with it."""
    devices = load_devices()
    reg = fake_registry(devices)
    bottom = next(d for d in devices if d.name == "bottom fans")
    reg[bottom.mac.lower()] = RfDevice(bottom.mac.lower(), MASTER, 8, 1, bottom.led_count, "", False)
    out = WirelessOutput(devices, None, None, {}, targets=["fans"], rf_devices=reg)
    assert [d.name for d in out.devices] == ["rear fans", "side fans"]
    assert "not bound" in out.unavailable["bottom fans"]
    assert set(out.rf) == {"rear fans", "side fans"}


def test_device_whose_led_count_moved_is_left_out_and_named():
    devices = load_devices()
    reg = fake_registry(devices)
    side = next(d for d in devices if d.name == "side fans")
    reg[side.mac.lower()] = RfDevice(side.mac.lower(), MASTER, 8, 1, side.led_count + 26, "", True)
    out = WirelessOutput(devices, None, None, {}, targets=["fans"], rf_devices=reg)
    assert [d.name for d in out.devices] == ["rear fans", "bottom fans"]
    assert out.unavailable["side fans"] == "devices.toml has 52 LEDs, L-Connect has 78"


def unbind(reg, *names, devices=None):
    """A registry with these devices dropped, as L-Connect's is while they are unbound."""
    devices = devices or load_devices()
    macs = {d.mac.lower() for d in devices if d.name in names}
    return {mac: r for mac, r in reg.items() if mac not in macs}


def test_refresh_brings_back_devices_that_were_bound_again():
    """The case after re-binding in L-Connect: a refresh must drive them, not a restart."""
    devices = load_devices()
    full = fake_registry(devices)
    out = WirelessOutput(devices, None, None, {}, rf_devices=unbind(full, "bottom fans", "HS II S1"))
    assert [d.name for d in out.devices] == ["rear fans", "side fans", "GPU strimer", "24-pin strimer"]

    plan, report = out.prepare_refresh(full)
    assert report["restored"] == ["HS II S1", "bottom fans"]
    assert report["lost"] == {} and report["changed"] == {} and report["unknown"] == []
    assert [d.name for d in out.devices] == ["rear fans", "side fans", "GPU strimer", "24-pin strimer"], \
        "nothing moves until the plan is applied"

    out.apply_retarget(plan)
    assert [d.name for d in out.devices] == [d.name for d in devices]
    assert out.unavailable == {} and set(out.rf) == {d.name for d in devices}
    assert set(out.buf.data) == {d.name for d in devices}, "the loop buffer covers them too"


def test_refresh_reports_a_device_that_has_gone_and_stops_driving_it():
    devices = load_devices()
    full = fake_registry(devices)
    out = WirelessOutput(devices, None, None, {}, rf_devices=full)
    plan, report = out.prepare_refresh(unbind(full, "side fans"))
    out.apply_retarget(plan)
    assert report["restored"] == []
    assert "gone from L-Connect's registry" in report["lost"]["side fans"]
    assert "side fans" not in [d.name for d in out.devices]
    assert "gone" in out.unavailable["side fans"]


def test_refresh_reports_a_fan_swapped_for_one_with_a_screen():
    """The one hardware change foreseen: the fan count holds, the group's identity does not."""
    devices = load_devices()
    before = fake_registry(devices)
    rear = next(d for d in devices if d.name == "rear fans")
    before[rear.mac.lower()] = replace(before[rear.mac.lower()], fans=2, lcd=(True, False))
    out = WirelessOutput(devices, None, None, {}, rf_devices=before)

    after = dict(before)
    after[rear.mac.lower()] = replace(before[rear.mac.lower()], lcd=(True, True))
    plan, report = out.prepare_refresh(after)
    out.apply_retarget(plan)
    assert report["changed"] == {"rear fans": "LCD screens fans 1 -> fans 1, 2"}
    assert report["restored"] == [] and report["lost"] == {}
    assert [d.name for d in out.devices] == [d.name for d in devices], "it is still the same group to drive"


def test_refresh_reports_every_difference_it_found_on_one_device():
    """The real 32:d6:ee:72:ab:3c move (`data/fan-inventory-2026-12-14/report.md`): the group went
    from 3 fans / 78 LEDs / 1 LCD to 2 fans / 52 LEDs / 2 LCDs at once, and the LED count is the
    reason it was undrivable, so no one difference may hide the others."""
    devices = load_devices()
    side = next(d for d in devices if d.name == "side fans")
    before = fake_registry(devices)
    before[side.mac.lower()] = replace(before[side.mac.lower()], fans=3, led_num=78, lcd=(True, False, False))
    out = WirelessOutput(devices, None, None, {}, rf_devices=before)
    assert "side fans" in out.unavailable, "78 LEDs where devices.toml says 52"

    after = dict(before)
    after[side.mac.lower()] = replace(before[side.mac.lower()], fans=2, led_num=side.led_count, lcd=(True, True))
    plan, report = out.prepare_refresh(after)
    out.apply_retarget(plan)
    assert report["restored"] == ["side fans"]
    said = report["changed"]["side fans"]
    assert "fan count 3 -> 2" in said
    assert "LED count 78 -> 52" in said
    assert "LCD screens fans 1 -> fans 1, 2" in said


def test_refresh_names_a_bound_device_devices_toml_does_not():
    devices = load_devices()
    full = fake_registry(devices)
    full["aa:bb:cc:dd:ee:ff"] = RfDevice("aa:bb:cc:dd:ee:ff", MASTER, 8, 9, 52, "TL W_NEW", True, 2, (True, True))
    out = WirelessOutput(devices, None, None, {}, rf_devices=fake_registry(devices))
    _, report = out.prepare_refresh(full)
    assert report["unknown"] == ["aa:bb:cc:dd:ee:ff"]


def test_refresh_that_cannot_be_resolved_leaves_the_run_alone():
    devices = load_devices()
    full = fake_registry(devices)
    out = WirelessOutput(devices, None, None, {}, rf_devices=full)
    nothing = {mac: replace(r, bound=False) for mac, r in full.items()}
    with pytest.raises(ValueError, match="no wireless device can be driven"):
        out.prepare_refresh(nothing)
    assert [d.name for d in out.devices] == [d.name for d in devices]
    assert out.unavailable == {}


def test_nothing_bound_at_all_is_still_refused():
    devices = load_devices()
    reg = {mac: RfDevice(mac, MASTER, 8, 1, r.led_num, "", False) for mac, r in fake_registry(devices).items()}
    with pytest.raises(ValueError, match="no wireless device can be driven"):
        WirelessOutput(devices, None, None, {}, rf_devices=reg)


def test_send_is_cheap_when_nothing_is_due():
    import tracemalloc

    out, t, clock = make_output(profile="sakura-hydroshift")
    out.lcd = None  # isolate the loop path
    out._tempo_key = ("free",)
    out._next_upload = 1e9
    out.bind_signals({"silent": 1.0})
    out.send({})
    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        for _ in range(5000):
            out.send({})
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    flt = [tracemalloc.Filter(False, tracemalloc.__file__)]
    growth = sum(s.size_diff for s in after.filter_traces(flt).compare_to(before.filter_traces(flt), "filename"))
    assert growth < 2048, growth
    assert t.count == 0
