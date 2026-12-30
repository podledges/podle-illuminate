"""`illuminate serve`: masters, live profile swaps, the HTTP API. Nothing touches USB or real audio."""

import gc
import http.client
import json
import queue
import socket
import threading
import time
import tomllib
import tracemalloc
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from podle.config import list_profiles, profiles_dir
from podle.control import Controller, FanHolds, Masters
from podle.outputs.preview import PreviewOutput
from podle.outputs.wireless import (
    WirelessCoverageError,
    WirelessOutput,
    WirelessPartialUploadError,
    WirelessUploadError,
)
from podle import serve
from podle.serve import SiteServer
from podle.signals import make_signal
from podle.signals.fake_audio import FakeAudio
from podle.themes import load_theme
from podle.wireless import registry
from podle.wireless.transport import DryRunTransport

from conftest import PUMP_AND_STRIMERS, stub_encode
from test_wireless_output import fake_registry


class StubSignal(FakeAudio):
    """Stands in for audio/app_audio/focus: same contract, no devices. Records start/stop."""

    def __init__(self, name):
        super().__init__()
        self.name = name
        self.started = self.stopped = 0

    def start(self):
        super().start()
        self.started += 1

    def stop(self):
        self.stopped += 1


def stub_signals(made):
    def make(name):
        s = make_signal(name) if name == "clock" else StubSignal(name)
        if made is not None:
            made.append(s)
        return s
    return make


def make_controller(devices, made=None):
    ctl = Controller(devices, make_signal=stub_signals(made))
    preview = PreviewOutput(devices, serve=False)
    ctl.engine.outputs.append(preview)
    return ctl, preview


def dry_wireless(devices, *args, **kwargs):
    kwargs.setdefault("rf_devices", fake_registry(devices))
    kwargs.setdefault("transport_factory", DryRunTransport)
    kwargs["settle_s"] = 0.0
    out = WirelessOutput(devices, *args, **kwargs)
    out._upload_device = lambda *args: None
    return stub_encode(out)


def recording_wireless(calls):
    def make(devices, *args, **kwargs):
        calls.append(kwargs["send"])
        return dry_wireless(devices, *args, **kwargs)
    return make


def _capture_error(errors, fn, *args):
    try:
        fn(*args)
    except Exception as e:
        errors.append(e)


# --- masters -------------------------------------------------------------------

def test_masters_scale_in_place(devices):
    m = Masters(devices)
    frames = {d.name: np.full((d.led_count, 3), 200, np.uint8) for d in devices}
    m.apply(frames)
    assert all((f == 200).all() for f in frames.values())  # 100% leaves frames alone

    m.set(brightness=0.5, groups={"fans": 0.5})
    m.apply(frames)
    for d in devices:
        expect = 50 if d.kind == "fans" else 100
        assert (frames[d.name] == expect).all(), d.name

    m.set(brightness=0.0)
    m.apply(frames)
    assert all((f == 0).all() for f in frames.values())


def test_masters_clamp_and_reject(devices):
    m = Masters(devices)
    m.set(brightness=7, speed=100)
    assert m.brightness == 1.0 and m.speed == 4.0
    with pytest.raises(ValueError):
        m.set(groups={"keyboard": 1.0})
    with pytest.raises(ValueError):
        m.set(brightness=float("nan"))


# --- fan holds -----------------------------------------------------------------

def test_hold_paints_one_fan_and_leaves_the_rest(devices):
    holds = FanHolds(devices)
    frames = {d.name: np.full((d.led_count, 3), 200, np.uint8) for d in devices}
    holds.set(["rear-lcd"], "#FF9ED8", 0.5)
    holds.apply(frames)
    rear = next(d for d in devices if d.name == "rear fans")
    lit = frames["rear fans"][rear.fan_slice(0)]
    assert (lit == [127, 79, 108]).all()  # #FF9ED8 at half brightness
    assert (frames["rear fans"][rear.fan_slice(1)] == 200).all()  # the fan beside it is untouched
    assert all((frames[d.name] == 200).all() for d in devices if d.name != "rear fans")

    holds.release(["rear-lcd"])
    holds.apply(frames)
    assert (frames["rear fans"][rear.fan_slice(0)] == [127, 79, 108]).all()  # release stops painting,
    holds.set(["rear-plain"], "#00FF00")  # it does not repaint what the theme had there
    frames["rear fans"][:] = 200
    holds.apply(frames)
    assert (frames["rear fans"][rear.fan_slice(0)] == 200).all()
    assert (frames["rear fans"][rear.fan_slice(1)] == [0, 255, 0]).all()


def test_hold_keeps_what_it_is_not_given(devices):
    holds = FanHolds(devices)
    holds.set(["side-1"], "#102030", 0.5)
    holds.set(["side-1"], brightness=1.0)
    assert holds.as_dict() == {"side-1": {"color": "#102030", "brightness": 1.0}}
    holds.set(["side-1"], color="#FFFFFF")
    assert holds.as_dict()["side-1"] == {"color": "#FFFFFF", "brightness": 1.0}
    holds.release()
    assert holds.as_dict() == {}


def test_a_reader_of_the_holds_is_never_edited_underneath_it(devices):
    """`/api/state` reads the holds off the request thread while the engine thread changes them,
    with no lock between the two, so a change must leave what a reader already has alone."""
    holds = FanHolds(devices)
    holds.set(["rear-lcd"], "#FF0000", 1.0)
    reading = holds.held  # what a poll is part way through walking

    holds.set(["side-1"], "#00FF00", 0.5)
    holds.set(["rear-lcd"], brightness=0.25)
    holds.release(["rear-lcd"])

    assert dict(reading) == {"rear-lcd": {"color": "#FF0000", "brightness": 1.0}}
    assert holds.as_dict() == {"side-1": {"color": "#00FF00", "brightness": 0.5}}


def test_hold_rejects_unknown_fans_and_colours(devices):
    holds = FanHolds(devices)
    for bad in (["no-such-fan"], "rear-lcd", {"rear-lcd": 1}):
        with pytest.raises(ValueError):
            holds.set(bad, "#FFFFFF")
    with pytest.raises(ValueError):
        holds.set(["rear-lcd"], "red")
    assert holds.as_dict() == {}


def test_every_fan_in_the_case_can_be_held(devices):
    holds = FanHolds(devices)
    expected = {"rear-lcd", "rear-plain", "side-1", "side-2", "bottom-1", "bottom-2", "bottom-3"}
    assert set(holds.fans) == expected
    frames = {d.name: np.zeros((d.led_count, 3), np.uint8) for d in devices}
    for fan in expected:  # one at a time: each lights its own LEDs and nothing else
        holds.set([fan], "#FFFFFF")
        holds.apply(frames)
        lit = sum(int((frames[name] == 255).all(axis=1).sum()) for name in frames)
        assert lit == 26, fan
        holds.release([fan])
        for f in frames.values():
            f.fill(0)


def test_holds_survive_a_profile_switch_and_dim_with_the_masters(devices):
    ctl, _ = make_controller(devices)
    try:
        ctl.switch("sakura")
        ctl.hold_fans(["side-2"], "#FFFFFF", 1.0)
        side = next(d for d in devices if d.name == "side fans")
        ctl.engine.tick(0.1)
        assert (ctl.engine.frames["side fans"][side.fan_slice(1)] == 255).all()

        ctl.switch("cyberpunk")
        ctl.engine.tick(0.2)
        assert ctl.holds.as_dict() == {"side-2": {"color": "#FFFFFF", "brightness": 1.0}}
        assert (ctl.engine.frames["side fans"][side.fan_slice(1)] == 255).all()

        ctl.set_masters(brightness=0.5)
        ctl.engine.tick(0.3)
        assert (ctl.engine.frames["side fans"][side.fan_slice(1)] == 127).all()

        ctl.set_power(False)  # a held fan still goes out with everything else
        ctl.engine.tick(0.4)
        assert (ctl.engine.frames["side fans"] == 0).all()
    finally:
        ctl.close()


def test_refresh_drives_devices_bound_in_l_connect_while_the_server_runs(devices, monkeypatch):
    """Bind the bottom fans, the 24-pin Strimer and the pump in L-Connect, press Refresh, drive them."""
    full = fake_registry(devices)
    was_out = ("bottom fans", "24-pin strimer", "HS II S1")
    ctl, _ = make_controller(devices)
    ctl.switch("sakura")
    out_macs = {d.mac.lower() for d in devices if d.name in was_out}
    w = dry_wireless(
        devices, ctl.theme, ctl.loop_render, ctl.wireless_params(),
        rf_devices={mac: r for mac, r in full.items() if mac not in out_macs},
    )
    ctl.attach_wireless(w)
    uploads = {}
    stub_encode(w, uploads)
    monkeypatch.setattr(registry, "load", lambda *a, **kw: full)  # L-Connect, after the binding
    w.open()
    try:
        w.upload_current()
        assert set(uploads) == {"rear fans", "side fans", "GPU strimer"}
        assert all(name in ctl.state()["wireless"]["unavailable"] for name in was_out)
        assert [g["unavailable"] for g in ctl.fan_groups() if g["name"] == "bottom fans"] != [None]
        uploads.clear()

        report = ctl.refresh_devices()

        assert report["restored"] == sorted(was_out)
        assert set(uploads) == {d.name for d in devices}, "everything is re-uploaded, including what came back"
        assert ctl.state()["wireless"]["unavailable"] == {}
        assert all(g["unavailable"] is None for g in ctl.fan_groups())
        ctl.hold_fans(["bottom-2"], "#FF0000", 1.0)  # and a fan that came back can now be held
        bottom = next(d for d in devices if d.name == "bottom fans")
        ctl.engine.tick(0.1)
        assert (ctl.engine.frames["bottom fans"][bottom.fan_slice(1)] == [255, 0, 0]).all()
    finally:
        w.close()
        ctl.close()


def test_a_hold_outside_the_profile_targets_is_driven_until_released(devices):
    """Holding a fan the profile leaves out plays on that fan's group; releasing hands it back."""
    ctl, _ = make_controller(devices)
    ctl.switch(PUMP_AND_STRIMERS)  # targets the pump and Strimers only
    cfg = ctl.profile.wireless
    profile_targets = {d.name for d in devices if d.kind in {"pump", "strimer"}}
    w = dry_wireless(devices, ctl.theme, ctl.loop_render, ctl.wireless_params(), targets=cfg["targets"])
    ctl.attach_wireless(w)
    uploads = {}
    stub_encode(w, uploads)
    w.open()
    try:
        w.upload_current()
        assert set(uploads) == profile_targets

        uploads.clear()
        ctl.hold_fans(["rear-lcd"], "#FF0000", 1.0)
        w.upload_current()
        rear = next(d for d in devices if d.name == "rear fans")
        assert set(uploads) == profile_targets | {"rear fans"}
        assert (uploads["rear fans"][:, rear.fan_slice(0)] == [252, 0, 0]).all()
        assert not (uploads["rear fans"][:, rear.fan_slice(1)] == [252, 0, 0]).all()
        ctl.engine.tick(0.1)
        assert (ctl.engine.frames["rear fans"][rear.fan_slice(0)] == [255, 0, 0]).all()

        uploads.clear()
        ctl.release_fans(["rear-lcd"])
        assert not (uploads["rear fans"][:, rear.fan_slice(0)] == [252, 0, 0]).all()
        assert {d.name for d in w.devices} == profile_targets
        uploads.clear()
        w.upload_current()
        assert set(uploads) == profile_targets
    finally:
        w.close()
        ctl.close()


def test_a_hold_on_a_group_the_targets_reach_by_kind_leaves_the_loop_alone(devices):
    """`--targets fans` already reaches every fan group, so holding and releasing never retargets."""
    ctl, _ = make_controller(devices)
    ctl.switch("sakura")
    ctl.set_react("music")
    w = dry_wireless(devices, ctl.theme, ctl.loop_render, ctl.wireless_params(), targets=["fans"])
    ctl.attach_wireless(w, ["fans"])
    paused = []
    pause = w.pause_for_retarget
    w.pause_for_retarget = lambda: (paused.append(1), pause())[1]
    w.open()
    try:
        ctl.switch("sakura")
        paused.clear()
        ctl.hold_fans(["rear-lcd"], "#FF0000", 1.0)
        assert w.targets == ["fans"]
        ctl.release_fans(["rear-lcd"])
        assert w.targets == ["fans"]
        assert paused == []
    finally:
        w.close()
        ctl.close()


def test_refresh_without_a_wireless_output_says_so(devices):
    ctl, _ = make_controller(devices)
    ctl.switch("sakura")
    try:
        with pytest.raises(ValueError, match="no registry to re-read"):
            ctl.refresh_devices()
    finally:
        ctl.close()


def test_holding_a_fan_reuploads_only_that_fan_to_the_wireless_loop(devices):
    """What the device actually plays: one fan's LEDs flat, every other LED as the profile had it."""
    ctl, _ = make_controller(devices)
    ctl.switch("sakura")
    w = dry_wireless(devices, ctl.theme, ctl.loop_render, ctl.wireless_params(), clock=lambda: 0.0)
    ctl.attach_wireless(w)
    uploads = {}
    stub_encode(w, uploads)
    w.open()
    try:
        w.upload_current()
        before = dict(uploads)
        uploads.clear()

        ctl.hold_fans(["rear-lcd"], "#FF0000", 1.0)
        w.send({})  # a hold makes an upload due, like a palette or master change
        deadline = time.perf_counter() + 5
        while time.perf_counter() < deadline and (w._jobs or w._busy.is_set() or not uploads):
            time.sleep(0.01)

        rear = next(d for d in devices if d.name == "rear fans")
        assert set(uploads) == set(before)
        held = uploads["rear fans"][:, rear.fan_slice(0)]
        assert (held == held[0, 0]).all(), "the held fan is one flat colour, every frame of the loop"
        assert tuple(held[0, 0]) == (252, 0, 0), "#FF0000 as the loop's 6-bit colour carries it"
        assert (uploads["rear fans"][:, rear.fan_slice(1)] == before["rear fans"][:, rear.fan_slice(1)]).all()
        assert all((uploads[name] == loop).all() for name, loop in before.items() if name != "rear fans")
    finally:
        w.close()
        ctl.close()


# --- controller ----------------------------------------------------------------

def test_switch_swaps_signals(devices):
    made = []
    ctl, preview = make_controller(devices, made)
    preview.open()
    try:
        ctl.switch("sakura")
        ctl.set_react("music")  # clock + audio
        assert ctl.profile.slug == "sakura" and ctl.react.mode == "music"
        audio = next(s for s in made if s.name == "audio")
        assert audio.started == 1 and audio in ctl.engine.signals
        ctl.engine.tick(0.1)

        ctl.set_react("off")
        ctl.switch("glacier-aurora")  # clock only: audio stops, its keys are zeroed
        assert audio.stopped == 1 and audio not in ctl.engine.signals
        assert ctl.engine.signal_values["beat"] == 0.0
        assert [s.name for s in ctl.engine.signals] == ["clock"]
    finally:
        ctl.close()
        preview.close()


def test_speed_scales_theme_clock(devices):
    ctl, _ = make_controller(devices)
    seen = []
    ctl.switch("sakura")
    ctl._render = lambda t, v, p, f: seen.append(t)
    ctl.set_masters(speed=2.0)
    for t in (0.0, 1.0, 2.0):
        ctl.engine.tick(t)
    assert seen == [0.0, 2.0, 4.0]
    ctl.close()


def test_switch_while_running_applies_on_engine_thread(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    th = threading.Thread(target=ctl.run, kwargs={"duration": 3.0})
    th.start()
    try:
        while not ctl._running:
            time.sleep(0.01)
        ctl.switch("glacier-aurora")
        ctl.set_masters(brightness=0.25)
        assert ctl.profile.slug == "glacier-aurora" and ctl.masters.brightness == 0.25
    finally:
        ctl.engine.stop()
        th.join()
        ctl.close()


def test_burst_of_switches_applies_only_the_newest(devices):
    """Clicks that pile up while a switch is being applied collapse to the last one."""
    ctl, _ = make_controller(devices)
    ctl.switch("sakura")
    prepared = []
    real = ctl._prepare
    ctl._prepare = lambda slug, *rest: prepared.append(slug) or real(slug, *rest)
    threads = []
    with ctl._lock:  # a switch is "in progress"; queue three more behind it, in order
        for i, slug in enumerate(["glacier-aurora", "sakura", "cyberpunk"]):
            th = threading.Thread(target=ctl.switch, args=(slug,))
            th.start()
            threads.append(th)
            while ctl._requests["profile"] < 2 + i:
                time.sleep(0.001)
    for th in threads:
        th.join(5)
    try:
        assert prepared == ["cyberpunk"]
        assert ctl.profile.slug == "cyberpunk"
    finally:
        ctl.close()


def test_swapping_profiles_does_not_leak(devices):
    """Swap between every profile while ticking; after a warm-up lap, memory must not grow."""
    ctl, preview = make_controller(devices)
    preview.open()
    slugs = list_profiles()
    t = 0.0

    def lap():
        nonlocal t
        for slug in slugs:
            ctl.switch(slug)
            ctl.set_masters(brightness=0.5, speed=1.5, groups={"fans": 0.7})
            ctl.hold_fans(["rear-lcd", "bottom-3"], "#FF9ED8", 0.6)
            for _ in range(30):
                t += 1 / 30
                ctl.engine.tick(t)
            ctl.release_fans()

    try:
        # Trace from the start, so the live state of whichever profile is active nets out.
        tracemalloc.start()
        try:
            lap()
            gc.collect()
            before = tracemalloc.take_snapshot()
            for _ in range(5):
                lap()
            gc.collect()
            after = tracemalloc.take_snapshot()
        finally:
            tracemalloc.stop()
    finally:
        ctl.close()
        preview.close()
    ignore = [tracemalloc.Filter(False, tracemalloc.__file__)]
    stats = after.filter_traces(ignore).compare_to(before.filter_traces(ignore), "lineno")
    growth = sum(s.size_diff for s in stats)
    top = "\n".join(str(s) for s in stats[:5])
    assert growth < 16384, f"grew {growth} bytes over 5 laps of swaps\n{top}"


def test_wireless_switch_becomes_active_after_upload(devices, monkeypatch):
    ctl, _ = make_controller(devices)
    ctl.switch(PUMP_AND_STRIMERS)
    cfg = ctl.profile.wireless
    w = dry_wireless(
        devices,
        ctl.theme,
        ctl.loop_render,
        ctl.wireless_params(),
        targets=cfg.get("targets"),
    )
    ctl.attach_wireless(w)
    w.open()
    w.upload_current()
    uploaded = []
    upload_started = threading.Event()
    release_upload = threading.Event()

    def upload_device(device, rf, eff):
        upload_started.set()
        assert ctl.profile.slug == "pump-and-strimers"
        assert release_upload.wait(5)
        uploaded.append(device.name)

    monkeypatch.setattr(w, "_upload_device", upload_device)
    error = []
    thread = threading.Thread(target=lambda: _capture_error(error, ctl.switch, "sakura"))
    thread.start()
    try:
        assert upload_started.wait(5)
        assert ctl.profile.slug == "pump-and-strimers"
        ticks = ctl.engine.ticks
        ctl.engine.tick(0.1)
        assert ctl.engine.ticks == ticks + 1
        assert ctl.profile.slug == "pump-and-strimers"
        release_upload.set()
        thread.join(5)
        assert not thread.is_alive() and not error
        all_names = {d.name for d in devices}
        assert ctl.profile.slug == "sakura"
        assert set(uploaded) == all_names
        assert {d.name for d in w.devices} == set(w.rf) == set(w.buf.data) == all_names

        previous = (ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf)
        removed = sorted(d.name for d in devices if d.kind == "fans")
        with pytest.raises(WirelessCoverageError) as exc:
            ctl.switch(PUMP_AND_STRIMERS)
        assert all(name in str(exc.value) for name in removed)
        assert all(
            current is old
            for current, old in zip((ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf), previous)
        )
    finally:
        release_upload.set()
        if thread.is_alive():
            thread.join(5)
        w.close()
        ctl.close()


def test_wireless_switch_renders_on_engine_thread_and_uploads_on_caller(devices, monkeypatch):
    ctl, _ = make_controller(devices)
    ctl.switch(PUMP_AND_STRIMERS)
    cfg = ctl.profile.wireless
    w = dry_wireless(
        devices,
        ctl.theme,
        ctl.loop_render,
        ctl.wireless_params(),
        targets=cfg.get("targets"),
    )
    ctl.attach_wireless(w)
    ready = threading.Event()
    render_threads = []
    wait_threads = []
    upload_threads = []
    real_render = w.render_retarget
    real_wait = w.wait_for_retarget_upload
    real_upload = w.upload_retarget

    def render_retarget(*args):
        render_threads.append(threading.get_ident())
        return real_render(*args)

    def wait_for_retarget_upload(*args):
        wait_threads.append(threading.get_ident())
        return real_wait(*args)

    def upload_retarget(*args):
        upload_threads.append(threading.get_ident())
        return real_upload(*args)

    monkeypatch.setattr(w, "render_retarget", render_retarget)
    monkeypatch.setattr(w, "wait_for_retarget_upload", wait_for_retarget_upload)
    monkeypatch.setattr(w, "upload_retarget", upload_retarget)
    thread = threading.Thread(target=ctl.run, kwargs={"on_ready": ready.set})
    caller = threading.get_ident()
    try:
        thread.start()
        assert ready.wait(5)
        assert thread.is_alive()
        ctl.switch("sakura")
        assert ctl.profile.slug == "sakura"
        assert render_threads == [thread.ident]
        assert wait_threads == upload_threads == [caller]
    finally:
        ctl.engine.stop()
        thread.join(5)
        ctl.close()
        assert not thread.is_alive()


def test_wireless_upload_failure_keeps_previous_profile_active(devices, monkeypatch):
    ctl, _ = make_controller(devices)
    ctl.switch(PUMP_AND_STRIMERS)
    cfg = ctl.profile.wireless
    now = [0.0]
    transport = DryRunTransport()
    w = dry_wireless(
        devices,
        ctl.theme,
        ctl.loop_render,
        ctl.wireless_params(),
        targets=cfg.get("targets"),
        lcd=ctl.profile.lcd,
        clock=lambda: now[0],
        transport_factory=lambda: transport,
    )
    ctl.attach_wireless(w)
    w.open()
    w.upload_current()
    previous = (ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf)
    failed_index = 1
    applied = []

    def fail_partway(device, rf, eff):
        if device.name == devices[failed_index].name:
            raise OSError("forced upload failure")
        applied.append(device.name)

    monkeypatch.setattr(w, "_upload_device", fail_partway)
    try:
        with pytest.raises(WirelessPartialUploadError) as exc:
            ctl.switch("sakura")
        missing = [d.name for d in devices[failed_index:]]
        message = str(exc.value)
        assert devices[0].name in message
        assert all(name in message for name in missing)
        assert "did NOT complete" in message
        assert "known to be wrong" in message
        assert "re-apply a profile" in message
        assert applied == [devices[0].name]
        assert all(
            current is old
            for current, old in zip((ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf), previous)
        )
        assert w.suspended

        blocked_packets = len(transport.packets)
        ctl.engine.signal_values.update({"bpm": 120.0, "bpm_conf": 1.0, "silent": 0.0})
        now[0] = max(w.refresh_s, w.lcd_interval) + 1.0
        assert now[0] >= w._next_lcd and now[0] >= w._next_upload
        assert w._tempo() != w._tempo_key
        queue = w._queue
        queued = []
        monkeypatch.setattr(w, "_queue", lambda job: queued.append(job[0]))
        w.send({})
        assert queued == []
        assert len(transport.packets) == blocked_packets
        monkeypatch.setattr(w, "_queue", queue)

        def fail_before_first(device, rf, eff):
            raise OSError("forced clean upload failure")

        monkeypatch.setattr(w, "_upload_device", fail_before_first)
        with pytest.raises(WirelessUploadError) as clean_exc:
            ctl.switch(PUMP_AND_STRIMERS)
        assert not isinstance(clean_exc.value, WirelessPartialUploadError)
        assert w.suspended

        packets_after_failed_reapply = len(transport.packets)
        now[0] += max(w.refresh_s, w.lcd_interval) + 1.0
        queue = w._queue
        queued = []
        monkeypatch.setattr(w, "_queue", lambda job: queued.append(job[0]))
        w.send({})
        assert queued == []
        assert len(transport.packets) == packets_after_failed_reapply
        monkeypatch.setattr(w, "_queue", queue)

        completed = []
        uploaded = threading.Event()

        def succeed(device, rf, eff):
            completed.append(device.name)
            if len(completed) == len(w.devices):
                uploaded.set()

        monkeypatch.setattr(w, "_upload_device", succeed)
        ctl.switch(PUMP_AND_STRIMERS)
        assert ctl.profile.slug == "pump-and-strimers"
        assert not w.suspended
        assert completed == [d.name for d in w.devices]
        assert len(transport.packets) > blocked_packets

        completed.clear()
        uploaded.clear()
        packets_after_reapply = len(transport.packets)
        ctl.engine.signal_values["bpm"] = 140.0
        now[0] += max(w.refresh_s, w.lcd_interval) + 1.0
        w.send({})
        now[0] += 1.0  # a new tempo has to last before it is worth an upload
        w.send({})
        assert uploaded.wait(5)
        assert completed == [d.name for d in w.devices]
        assert len(transport.packets) > packets_after_reapply
    finally:
        w.close()
        ctl.close()


def test_wireless_lcd_failure_prevents_activation(devices, tmp_path, monkeypatch):
    ctl, _ = make_controller(devices)
    ctl.switch(PUMP_AND_STRIMERS)
    cfg = ctl.profile.wireless
    w = dry_wireless(
        devices,
        ctl.theme,
        ctl.loop_render,
        ctl.wireless_params(),
        targets=cfg.get("targets"),
        lcd=ctl.profile.lcd,
    )
    ctl.attach_wireless(w)
    w.open()
    w.upload_current()
    previous = (ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf)
    source = Path(PUMP_AND_STRIMERS)
    (tmp_path / "hydro-lcd.toml").write_bytes(source.read_bytes())
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)

    def fail_lcd(*args):
        raise OSError("forced LCD failure")

    monkeypatch.setattr(w, "_write_lcd", fail_lcd)
    try:
        with pytest.raises(WirelessPartialUploadError) as exc:
            ctl.switch("hydro-lcd")
        pump = next(d.name for d in devices if d.kind == "pump")
        message = str(exc.value)
        assert pump in message and "did NOT complete" in message
        assert all(
            current is old
            for current, old in zip((ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf), previous)
        )
    finally:
        w.close()
        ctl.close()


def test_power_off_blacks_out_leds_and_keeps_the_pump_lcd_on(devices):
    """The contract docs/home-assistant.md states: power covers the LEDs, never a profile's pump LCD."""
    ctl, _ = make_controller(devices)
    ctl.switch(PUMP_AND_STRIMERS)
    cfg = ctl.profile.wireless
    w = dry_wireless(
        devices,
        ctl.theme,
        ctl.loop_render,
        ctl.wireless_params(),
        targets=cfg.get("targets"),
        lcd=ctl.profile.lcd,
    )
    ctl.attach_wireless(w)
    w.open()
    try:
        ctl.set_power(False)
        ctl.engine.tick(1.0)
        assert all(not f.any() for f in ctl.engine.frames.values())
        end = time.time() + 5
        while not w.stats.lcd_updates and time.time() < end:
            time.sleep(0.01)
        assert w.stats.lcd_updates  # the 2-inch pump screen keeps showing while the LEDs are dark
        assert not w.stats.errors
    finally:
        w.close()
        ctl.close()


def test_wireless_pause_failure_stops_prepared_signals(devices, monkeypatch):
    made = []
    ctl, _ = make_controller(devices, made)
    ctl.switch("sakura")
    previous = ctl.profile
    w = WirelessOutput(
        devices,
        ctl.theme,
        ctl.loop_render,
        ctl.wireless_params(),
        rf_devices=fake_registry(devices),
        transport_factory=DryRunTransport,
    )
    ctl.attach_wireless(w)
    w._suspended.set()

    def fail_pause():
        raise RuntimeError("forced pause failure")

    monkeypatch.setattr(w, "pause_for_retarget", fail_pause)
    try:
        with pytest.raises(RuntimeError, match="forced pause failure"):
            ctl.set_react("music")
        audio = [s for s in made if s.name == "audio"]
        assert len(audio) == 1
        assert audio[0].started == 1 and audio[0].stopped == 1
        assert ctl.profile is previous
        assert "audio" not in ctl._signals
        assert [s.name for s in ctl.engine.signals] == ["clock"]
        assert w.suspended
    finally:
        ctl.close()
    assert audio[0].stopped == 1


def test_apply_timeout_cancels_install_and_stops_prepared_signals(devices, monkeypatch):
    made = []
    ctl, _ = make_controller(devices, made)
    ctl.switch("sakura")
    previous = ctl.profile
    monkeypatch.setattr("podle.control.APPLY_TIMEOUT_S", 0.01)
    ctl._running = True
    try:
        with pytest.raises(RuntimeError, match="didn't apply"):
            ctl.set_react("music")
        audio = [s for s in made if s.name == "audio"]
        assert len(audio) == 1
        assert audio[0].started == 1 and audio[0].stopped == 1
        assert ctl.profile is previous
        assert "audio" not in ctl._signals
        assert len(ctl.engine._calls) == 1
        ctl.engine.tick(0.0)
        assert ctl.profile is previous
        assert "audio" not in ctl._signals
        assert not ctl.engine._calls
    finally:
        ctl._running = False
        ctl.close()
    assert audio[0].stopped == 1


def test_keyboard_interrupt_in_engine_callback_stops_switch_cleanly(devices, monkeypatch):
    made = []
    ctl, _ = make_controller(devices, made)
    ctl.switch("sakura")
    previous = ctl.profile
    w = dry_wireless(devices, ctl.theme, ctl.loop_render, ctl.wireless_params())
    ctl.attach_wireless(w)
    w.open()
    w.upload_current()

    def interrupt(prep):
        raise KeyboardInterrupt

    monkeypatch.setattr(ctl, "_install", interrupt)
    ctl._running = True
    error = []
    thread = threading.Thread(target=lambda: _capture_error(error, ctl.set_react, "music"))
    thread.start()
    try:
        deadline = time.time() + 5
        while not ctl.engine._calls and time.time() < deadline:
            time.sleep(0.001)
        assert ctl.engine._calls
        # The wireless render is queued first; the interrupting install follows once the upload ends.
        with pytest.raises(KeyboardInterrupt):
            while time.time() < deadline:
                ctl.engine.tick(0.0)
                time.sleep(0.001)
        thread.join(5)
        assert not thread.is_alive()
        assert len(error) == 1 and isinstance(error[0], RuntimeError)
        audio = [s for s in made if s.name == "audio"]
        assert len(audio) == 1 and audio[0].stopped == 1
        assert ctl.profile is previous
    finally:
        ctl._running = False
        if thread.is_alive():
            thread.join(5)
        w.close()
        ctl.close()


def test_invalid_wireless_retarget_leaves_previous_profile_intact(devices, tmp_path, monkeypatch):
    ctl, _ = make_controller(devices)
    ctl.switch(PUMP_AND_STRIMERS)
    cfg = ctl.profile.wireless
    w = WirelessOutput(
        devices,
        ctl.theme,
        ctl.loop_render,
        ctl.wireless_params(),
        targets=cfg.get("targets"),
        rf_devices=fake_registry(devices),
        transport_factory=DryRunTransport,
    )
    ctl.attach_wireless(w)
    previous = (ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf)
    (tmp_path / "bad-target.toml").write_text(
        'name = "Bad target"\ntheme = "sakura_frost"\n[wireless]\ntargets = ["keyboard"]\n'
    )
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)

    with pytest.raises(ValueError, match="match no device"):
        ctl.switch("bad-target")

    assert all(
        current is old
        for current, old in zip((ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf), previous)
    )
    assert not w._suspended.is_set()
    ctl.close()


# --- HTTP ----------------------------------------------------------------------

@pytest.fixture
def site(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    preview.open()
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        yield srv
    finally:
        srv.close()
        preview.close()
        ctl.close()


def request(srv, method, path, body=None, headers=None):
    port = srv._server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", **(headers or {})}
    conn.request(method, path, None if body is None else json.dumps(body), h)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, data


def test_site_serves_page_and_css(site):
    status, body = request(site, "GET", "/")
    assert status == 200 and b"PodleIlluminate" in body
    status, body = request(site, "GET", "/site.css")
    assert status == 200 and b"neon" in body


def test_api_lists_profiles_with_palettes(site):
    status, body = request(site, "GET", "/api/profiles")
    profiles = json.loads(body)
    assert status == 200 and {p["slug"] for p in profiles} == set(list_profiles())
    active = [p for p in profiles if p["active"]]
    assert [p["slug"] for p in active] == ["sakura"]
    assert all(c.startswith("#") for p in profiles for c in p["palette"].values())
    # The tile band is the rendered palette: theme defaults merged with the profile's own [palette].
    calm = next(p for p in profiles if p["slug"] == "voice-calm")
    assert calm["palette"] == load_theme("glacier_aurora").PALETTE


def test_api_switch_and_masters(site):
    status, body = request(site, "POST", "/api/profile", {"slug": "glacier-aurora"})
    assert status == 200 and json.loads(body)["profile"] == "glacier-aurora"
    status, body = request(site, "POST", "/api/masters", {"brightness": 0.4, "groups": {"pump": 0.5}})
    m = json.loads(body)["masters"]
    assert status == 200 and m["brightness"] == 0.4 and m["groups"]["pump"] == 0.5


def test_api_reports_wireless_upload_failure_without_advancing_profile(devices, monkeypatch):
    ctl, preview = make_controller(devices)
    ctl.switch(PUMP_AND_STRIMERS)
    cfg = ctl.profile.wireless
    w = dry_wireless(
        devices,
        ctl.theme,
        ctl.loop_render,
        ctl.wireless_params(),
        targets=cfg.get("targets"),
    )
    ctl.attach_wireless(w)
    preview.open()
    w.open()
    w.upload_current()

    uploaded = []

    def fail_upload(device, rf, eff):
        if uploaded:
            raise OSError("failed")
        uploaded.append(device.name)

    monkeypatch.setattr(w, "_upload_device", fail_upload)
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        status, body = request(srv, "POST", "/api/profile", {"slug": "sakura"})
        error = json.loads(body)["error"]
        assert status == 500
        assert "WirelessPartialUploadError" in error
        assert "did NOT complete" in error
        assert all(d.name in error for d in devices)
        status, body = request(srv, "GET", "/api/state")
        state = json.loads(body)
        assert status == 200 and state["profile"] == "pump-and-strimers"
        assert set(state["wireless"]["devices"]) == {d.name for d in devices if d.kind in {"pump", "strimer"}}
    finally:
        srv.close()
        w.close()
        preview.close()
        ctl.close()


def test_api_refuses_profile_that_would_drop_wireless_devices(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    w = dry_wireless(devices, ctl.theme, ctl.loop_render, ctl.wireless_params())
    ctl.attach_wireless(w)
    preview.open()
    w.open()
    w.upload_current()
    transport = w._transport
    before_packets = transport.count
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        removed = sorted(d.name for d in devices if d.kind == "fans")
        status, body = request(srv, "POST", "/api/profile", {"slug": PUMP_AND_STRIMERS})
        error = json.loads(body)["error"]
        assert status == 400
        assert all(name in error for name in removed)
        assert transport.count == before_packets
        status, body = request(srv, "GET", "/api/state")
        state = json.loads(body)
        assert status == 200 and state["profile"] == "sakura"
        assert set(state["wireless"]["devices"]) == {d.name for d in devices}
        status, body = request(srv, "GET", "/api/profiles")
        assert [p["slug"] for p in json.loads(body) if p["active"]] == ["sakura"]
    finally:
        srv.close()
        w.close()
        preview.close()
        ctl.close()


def test_api_holds_and_releases_fans(site):
    ctl = site.controller
    status, body = request(site, "POST", "/api/fans", {"fans": ["rear-lcd"], "color": "#FF9ED8", "brightness": 0.5})
    held = json.loads(body)["fans"]["held"]
    assert status == 200 and held == {"rear-lcd": {"color": "#FF9ED8", "brightness": 0.5}}
    rear = next(d for d in ctl.devices if d.name == "rear fans")
    ctl.engine.tick(0.1)
    assert (ctl.engine.frames["rear fans"][rear.fan_slice(0)] == [127, 79, 108]).all()

    status, body = request(site, "POST", "/api/fans", {"fans": ["side-1", "side-2"], "color": "#5CE1E6"})
    held = json.loads(body)["fans"]["held"]
    assert status == 200 and set(held) == {"rear-lcd", "side-1", "side-2"}
    assert held["side-1"] == {"color": "#5CE1E6", "brightness": 1.0}

    status, body = request(site, "POST", "/api/fans", {"fans": ["side-1"], "release": True})
    assert status == 200 and set(json.loads(body)["fans"]["held"]) == {"rear-lcd", "side-2"}
    status, body = request(site, "POST", "/api/fans", {"release": True})
    assert status == 200 and json.loads(body)["fans"]["held"] == {}


def test_api_refresh_rereads_the_registry_and_reports_what_changed(devices, monkeypatch):
    full = fake_registry(devices)
    bottom = next(d for d in devices if d.name == "bottom fans")
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    w = dry_wireless(
        devices, ctl.theme, ctl.loop_render, ctl.wireless_params(),
        rf_devices={mac: r for mac, r in full.items() if mac != bottom.mac.lower()},
    )
    ctl.attach_wireless(w)
    monkeypatch.setattr(registry, "load", lambda *a, **kw: full)
    preview.open()
    w.open()
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        status, body = request(srv, "GET", "/api/state")
        assert "bottom fans" in json.loads(body)["wireless"]["unavailable"]

        status, body = request(srv, "POST", "/api/refresh", {})
        state = json.loads(body)
        assert status == 200
        assert state["refresh"] == {"restored": ["bottom fans"], "lost": {}, "changed": {}, "unknown": []}
        assert state["wireless"]["unavailable"] == {}
        assert "bottom fans" in state["wireless"]["devices"]

        status, body = request(srv, "GET", "/api/state")  # and the plain state agrees afterwards
        assert json.loads(body)["wireless"]["unavailable"] == {}
    finally:
        srv.close()
        w.close()
        preview.close()
        ctl.close()


def test_api_refresh_without_wireless_is_a_clear_refusal(site):
    status, body = request(site, "POST", "/api/refresh", {})
    assert status == 400
    assert "no registry to re-read" in json.loads(body)["error"]


def test_api_state_lists_every_fan_by_position(site):
    status, body = request(site, "GET", "/api/state")
    groups = json.loads(body)["fans"]["groups"]
    assert status == 200
    assert [(g["position"], [f["id"] for f in g["fans"]]) for g in groups] == [
        ("rear", ["rear-lcd", "rear-plain"]),
        ("side", ["side-1", "side-2"]),
        ("bottom", ["bottom-1", "bottom-2", "bottom-3"]),
    ]
    assert [f["label"] for g in groups for f in g["fans"]][:2] == ["rear LCD", "rear plain"]
    assert all(g["unavailable"] is None for g in groups)  # no wireless output: nothing is ruled out


@pytest.mark.parametrize("path, body", [
    ("/api/profile", {"slug": "no-such-profile"}),
    ("/api/profile", {}),
    ("/api/masters", {"groups": {"keyboard": 1}}),
    ("/api/masters", {"groups": [1]}),
    ("/api/power", {}),
    ("/api/power", {"on": 1}),
    ("/api/power", {"on": "off"}),
    ("/api/fans", {}),
    ("/api/fans", {"fans": []}),
    ("/api/fans", {"fans": "rear-lcd", "color": "#FFFFFF"}),
    ("/api/fans", {"fans": ["no-such-fan"], "color": "#FFFFFF"}),
    ("/api/fans", {"fans": ["rear-lcd"], "color": "red"}),
    ("/api/fans", {"fans": ["no-such-fan"], "release": True}),
])
def test_api_rejects_bad_input(site, path, body):
    status, _ = request(site, "POST", path, body)
    assert status == 400


def test_api_power_blacks_out_and_restores(site):
    ctl = site.controller
    ctl.set_masters(brightness=0.8)
    status, body = request(site, "POST", "/api/power", {"on": False})
    assert status == 200 and json.loads(body)["on"] is False
    ctl.engine.tick(1.0)
    assert all(not f.any() for f in ctl.engine.frames.values())
    assert ctl.masters.brightness == 0.8  # the stored brightness survives the blackout

    status, body = request(site, "POST", "/api/power", {"on": True})
    assert status == 200 and json.loads(body)["on"] is True
    ctl.engine.tick(2.0)
    assert any(f.any() for f in ctl.engine.frames.values())
    assert ctl.masters.brightness == 0.8


def test_api_state_reports_power_and_profile_slugs(site):
    status, body = request(site, "GET", "/api/state")
    state = json.loads(body)
    assert status == 200
    assert state["on"] is True
    # The Home Assistant select binds its options here, so these must be profiles/*.toml slugs.
    assert {"pink-nebula", "sakura", "glacier-aurora"} <= set(state["profiles"])
    assert state["profile"] in state["profiles"]


@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.example"},
    {"Host": "evil.example:8877"},
])
def test_api_rejects_other_sites(site, headers):
    status, _ = request(site, "POST", "/api/masters", {"brightness": 0}, headers)
    assert status == 403
    assert site.controller.masters.brightness == 1.0


def test_api_loopback_bind_rejects_lan_hosts(site):
    port = site._server.server_address[1]
    status, _ = request(site, "POST", "/api/masters", {"brightness": 0}, {"Host": f"192.168.0.9:{port}"})
    assert status == 403
    assert site.controller.masters.brightness == 1.0


@pytest.fixture
def discards(monkeypatch):
    """How many bytes each refused request had discarded server-side, in the order the handlers finished."""
    got = queue.Queue()
    real = serve._SiteHandler._discard

    def recorded(self):
        got.put(real(self))

    monkeypatch.setattr(serve._SiteHandler, "_discard", recorded)
    return got


def raw_post(srv, headers, body):
    """Open a socket and send the request head for `body`; the caller sends the body when it likes."""
    port = srv._server.server_address[1]
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    head = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "Content-Length": str(len(body)), **headers}
    s.sendall(b"POST /api/masters HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in head.items()).encode() + b"\r\n")
    return s


def read_reply(s):
    out = b""
    while chunk := s.recv(65536):
        out += chunk
    return out


@pytest.mark.parametrize("headers, size, status", [
    ({"Host": "192.168.0.9:{port}"}, 20, 403),
    ({"Origin": "http://evil.example"}, 20, 403),
    ({}, serve.MAX_BODY + 1000, 400),
])
def test_api_refusals_reach_a_client_whose_body_arrives_late(site, discards, headers, size, status):
    """The body lands after the server has refused the head: it is discarded unread, so the reply is not reset.

    Closing with unread bytes makes Windows send RST, which lost the 403 under load (`ConnectionAbortedError`)."""
    port = site._server.server_address[1]
    body = json.dumps({"brightness": 0, "pad": "x" * size}).encode()
    s = raw_post(site, {k: v.format(port=port) for k, v in headers.items()}, body)
    try:
        time.sleep(0.05)  # stands in for a slow client; any delay, or none, gives the same result
        s.sendall(body)
        reply = read_reply(s)
    finally:
        s.close()
    assert reply.startswith(f"HTTP/1.0 {status} ".encode())
    assert discards.get(timeout=5) == len(body)  # drained to the client's EOF, never parsed
    assert site.controller.masters.brightness == 1.0


def test_api_refusal_discards_at_most_the_byte_cap(site, discards, monkeypatch):
    monkeypatch.setattr(serve, "DISCARD_BYTES", 1000)
    monkeypatch.setattr(serve, "DISCARD_SECONDS", 30.0)
    body = b"x" * 5000
    s = raw_post(site, {"Host": "evil.example"}, body)
    try:
        assert read_reply(s).startswith(b"HTTP/1.0 403 ")
        s.sendall(body)  # more than the cap, and the socket stays open: only the cap ends the discard
        assert discards.get(timeout=5) == 1000
    finally:
        s.close()


def test_api_refusal_gives_up_on_a_stalled_sender(site, discards, monkeypatch):
    monkeypatch.setattr(serve, "DISCARD_SECONDS", 0.2)
    s = raw_post(site, {"Host": "evil.example"}, b"x" * 100)
    try:
        assert read_reply(s).startswith(b"HTTP/1.0 403 ")
        t0 = time.monotonic()
        assert discards.get(timeout=5) == 0  # never sends its body and never closes: only the time limit ends it
        assert time.monotonic() - t0 < 5
    finally:
        s.close()


@pytest.mark.parametrize("length", ["-1", "lots"])
def test_api_refuses_an_unusable_content_length_unread(site, discards, length):
    port = site._server.server_address[1]
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        s.sendall(f"POST /api/masters HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: {length}\r\n\r\n".encode())
        s.shutdown(socket.SHUT_WR)
        assert read_reply(s).startswith(b"HTTP/1.0 400 ")
    finally:
        s.close()
    assert discards.get(timeout=5) == 0


@pytest.fixture
def lan_site(devices):
    """`illuminate serve --host 0.0.0.0` as the docs tell Home Assistant users to run it."""
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    preview.open()
    srv = SiteServer(ctl, preview, host="0.0.0.0", port=0)
    srv.open()
    try:
        yield srv
    finally:
        srv.close()
        preview.close()
        ctl.close()


def test_api_lan_bind_trusts_ip_literals_only(lan_site):
    port = lan_site._server.server_address[1]

    for host, origin in [
        (f"192.168.0.9:{port}", None),  # Home Assistant calling by IP
        (f"127.0.0.1:{port}", None),
        (f"192.168.0.9:{port}", f"http://192.168.0.9:{port}"),  # the site opened from a phone
    ]:
        headers = {"Host": host, **({"Origin": origin} if origin else {})}
        status, _ = request(lan_site, "GET", "/api/state", headers=headers)
        assert status == 200, host

    for host in [f"my-pc:{port}", f"evil.example:{port}", "192.168.0.9:1", "192.168.0.9"]:
        status, _ = request(lan_site, "POST", "/api/masters", {"brightness": 0}, {"Host": host})
        assert status == 403, host
    # A page served from another box on the LAN is still another site, IP literal or not.
    for origin in ["http://evil.example", f"http://203.0.113.5:{port}", f"http://192.168.0.9:{port + 1}"]:
        status, _ = request(
            lan_site, "POST", "/api/masters", {"brightness": 0},
            {"Host": f"192.168.0.9:{port}", "Origin": origin},
        )
        assert status == 403, origin
    assert lan_site.controller.masters.brightness == 1.0


def test_lan_bind_refusal_tells_the_browser_to_use_the_ip(lan_site):
    """Browsing to http://podleputer:8877 must explain the refusal, not just say "forbidden"."""
    port = lan_site._server.server_address[1]
    status, body = request(lan_site, "GET", "/", headers={"Host": f"podleputer:{port}"})
    assert status == 403
    assert b"IP address" in body and b"hostname" in body
    assert b"podleputer" not in body  # never echo the rejected Host back into the page


def test_printed_url_connects_for_both_binds(site, lan_site):
    """The URL `illuminate serve` prints and opens has to be routable, so never the wildcard."""
    assert site.url == f"http://127.0.0.1:{site._server.server_address[1]}/"
    assert lan_site.url == f"http://127.0.0.1:{lan_site._server.server_address[1]}/"
    with urllib.request.urlopen(lan_site.url, timeout=5) as r:
        assert r.status == 200 and b"PodleIlluminate" in r.read()


@pytest.fixture
def profile_files(site, tmp_path, monkeypatch):
    """An editable catalog isolated from the checked-in profiles and all hardware."""
    source = profiles_dir()
    for slug in ("sakura", "glacier-aurora"):
        (tmp_path / f"{slug}.toml").write_bytes((source / f"{slug}.toml").read_bytes())
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    return tmp_path


def test_api_discovers_new_profiles_at_request_time(site, profile_files):
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200 and len(json.loads(body)) == 2
    (profile_files / "new-profile.toml").write_text('name = "New profile"\ntheme = "sakura_frost"\n')
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200
    assert {p["slug"] for p in json.loads(body)} == {"sakura", "glacier-aurora", "new-profile"}
    status, body = request(site, "POST", "/api/profile", {"slug": "new-profile"})
    assert status == 200 and json.loads(body)["profile"] == "new-profile"


def test_api_empty_catalog_keeps_running_profile(site, profile_files):
    for path in profile_files.glob("*.toml"):
        path.unlink()
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200 and json.loads(body) == []
    assert site.controller.state()["profile"] == "sakura"


@pytest.mark.parametrize("slug", ["broken", "sakura"])
def test_api_malformed_profile_does_not_break_catalog_or_active_state(site, profile_files, slug):
    (profile_files / f"{slug}.toml").write_text('theme = [invalid TOML')
    status, body = request(site, "GET", "/api/profiles")
    profiles = {p["slug"]: p for p in json.loads(body)}
    assert status == 200
    assert profiles[slug]["error"] and profiles[slug]["palette"] == {}
    assert profiles["sakura"]["active"]  # loaded state survives a bad edit on disk
    assert "error" not in profiles["glacier-aurora"]
    status, body = request(site, "POST", "/api/profile", {"slug": slug})
    assert status == 400 and json.loads(body)["error"]
    assert site.controller.state()["profile"] == "sakura"
    status, _ = request(site, "POST", "/api/profile", {"slug": "glacier-aurora"})
    assert status == 200  # a broken file never prevents selecting another profile


def test_api_state_only_offers_profiles_that_can_be_selected(site, profile_files):
    (profile_files / "broken.toml").write_text('theme = [invalid TOML')
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200 and any(p["slug"] == "broken" and p["error"] for p in json.loads(body))

    status, body = request(site, "GET", "/api/state")
    offered = json.loads(body)["profiles"]
    assert status == 200 and "sakura" in offered
    assert "broken" not in offered  # the HA select binds its options to this list
    status, _ = request(site, "POST", "/api/profile", {"slug": "broken"})
    assert status == 400  # which is exactly what offering it would have led to


def test_api_state_still_offers_the_active_profile_when_its_file_breaks(site, profile_files):
    """The HA select binds its state to `profile` and its options to `profiles`, so the two can't disagree."""
    (profile_files / "sakura.toml").write_text('theme = [invalid TOML')
    status, body = request(site, "GET", "/api/state")
    state = json.loads(body)
    assert status == 200 and state["profile"] == "sakura"
    assert state["profile"] in state["profiles"]  # else HA rejects the state as an invalid option
    assert "glacier-aurora" in state["profiles"]


def test_api_profile_disappearing_after_listing_leaves_active_unchanged(site, profile_files):
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200 and any(p["slug"] == "glacier-aurora" for p in json.loads(body))
    (profile_files / "glacier-aurora.toml").unlink()
    status, body = request(site, "POST", "/api/profile", {"slug": "glacier-aurora"})
    assert status == 400 and "no profile" in json.loads(body)["error"]
    status, body = request(site, "GET", "/api/state")
    assert status == 200 and json.loads(body)["profile"] == "sakura"


@pytest.mark.parametrize(
    ("extra", "expected_send"),
    [
        ([], [True]),
        (["--preview-only"], []),
        (["--dry-run"], [False]),
    ],
)
def test_serve_output_modes(extra, expected_send, monkeypatch, capsys):
    """The three documented serve modes (docs/setup.md): real lights, preview only, dry run.

    A bare `illuminate serve` sends; `--preview-only` and `--dry-run` are the only ways out.
    """
    from podle.cli import main

    calls = []
    monkeypatch.setattr("podle.cli.WirelessOutput", recording_wireless(calls))
    assert main(["serve", "sakura", "--duration", "0.01", "--port", "0", *extra]) == 0
    assert calls == expected_send
    output = capsys.readouterr().out
    if expected_send == [True]:
        assert "SENDING to hardware" in output
    elif expected_send == [False]:
        assert "dry run" in output
    else:
        assert "wireless ->" not in output


@pytest.mark.parametrize("profile", list_profiles())
def test_serve_starts_every_profile_with_a_device_l_connect_has_dropped(profile, monkeypatch, capsys):
    """The case as it really is: one group gone from L-Connect's registry, every profile still starts.

    The wireless loop leaves that group out, so a profile's reactions must not reach for it - the
    Cyberpunk default of scripts/lights.ps1 used to die here before anything was sent.
    """
    from podle.cli import main
    from podle.config import load_devices

    devices = load_devices()
    gone = next(d.mac.lower() for d in devices if d.name == "bottom fans")
    registry_now = {mac: r for mac, r in fake_registry(devices).items() if mac != gone}
    uploads = []

    def wireless(devices, *args, **kwargs):
        out = dry_wireless(devices, *args, rf_devices=registry_now, **kwargs)
        rendered = {}
        stub_encode(out, rendered)
        out._upload_device = lambda device, rf, eff: uploads.append((device.name, int(rendered[device.name].max())))
        return out

    monkeypatch.setattr("podle.cli.WirelessOutput", wireless)
    # The profiles' audio, app_audio and focus signals stand in for the real ones: this test is about
    # the wireless start, and a CI runner or Linux box has no audio device to open.
    from podle.signals import SIGNALS

    for name in [n for n in SIGNALS if n != "clock"]:
        monkeypatch.setitem(SIGNALS, name, lambda name=name: StubSignal(name))
    assert main(["serve", profile, "--dry-run", "--duration", "0.01", "--port", "0"]) == 0
    output = capsys.readouterr()
    assert "Traceback" not in output.err
    assert "not driven -> bottom fans" in output.out
    assert uploads and "bottom fans" not in dict(uploads)
    assert all(peak > 0 for _, peak in uploads), f"every driven device gets a lit loop: {uploads}"


def test_serve_refuses_both_mode_flags_at_once():
    from podle.cli import main

    with pytest.raises(SystemExit) as exit_info:
        main(["serve", "--preview-only", "--dry-run", "--duration", "0.01", "--port", "0"])
    assert exit_info.value.code == 2


@pytest.mark.parametrize("extra", [[], ["--preview-only"], ["--dry-run"]])
def test_serve_answers_the_lan_control_api_in_every_mode(extra, monkeypatch):
    """The Home Assistant command of docs/home-assistant.md, in all three serve modes.

    The API answers from this very process on a `--host 0.0.0.0` bind, for the profile asked
    for - so Home Assistant's entities come up whether or not wireless is driving.
    """
    import podle.serve
    from podle.cli import main

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)

    sites = []
    real_site, real_run = podle.serve.SiteServer, Controller.run
    monkeypatch.setattr(
        podle.serve, "SiteServer",
        lambda *a, **k: sites.append(real_site(*a, **k)) or sites[-1],
    )

    answered = []

    def run_and_ask(self, duration=None, on_ready=None):
        def ready():
            on_ready()
            port = sites[0]._server.server_address[1]
            answered.append(request(sites[0], "GET", "/api/state", headers={"Host": f"192.168.0.9:{port}"}))
        return real_run(self, duration=duration, on_ready=ready)

    monkeypatch.setattr(Controller, "run", run_and_ask)
    argv = ["serve", "pink-nebula", "--host", "0.0.0.0", "--duration", "0.05", "--port", "0", *extra]
    assert main(argv) == 0
    [(status, body)] = answered
    assert status == 200 and json.loads(body)["profile"] == "pink-nebula"


def test_serve_drives_the_home_pointed_at_by_podle_home(tmp_path, monkeypatch, capsys):
    """PODLE_HOME (src/podle/config.py) picks devices.toml and profiles/ for the run that drives."""
    from podle.cli import main

    (tmp_path / "devices.toml").write_text(
        '[[device]]\nname = "Only Fan"\nmac = "aa:bb:cc:dd:ee:01"\n'
        'kind = "fans"\nrole = "front"\nled_count = 8\nsegments = 1\n'
        'position = "rear"\nfans = ["Only Fan"]\n'
    )
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "only-here.toml").write_text(
        'name = "Only Here"\ntheme = "sakura_frost"\nsignals = ["clock"]\n'
    )
    monkeypatch.setenv("PODLE_HOME", str(tmp_path))

    driven = []

    def capture(devices, *args, **kwargs):
        driven.append(sorted(d.name for d in devices))
        return dry_wireless(devices, *args, **kwargs)

    monkeypatch.setattr("podle.cli.WirelessOutput", capture)
    assert main(["serve", "only-here", "--duration", "0.01", "--port", "0"]) == 0
    assert driven == [["Only Fan"]]
    assert "Only Here" in capsys.readouterr().out


def test_default_startup_does_not_substitute_another_profile(tmp_path, monkeypatch, capsys):
    from podle.cli import main

    (tmp_path / "working.toml").write_text('name = "Working"\ntheme = "sakura_frost"\n')
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    assert main(["serve", "--duration", "0.01", "--port", "0"]) == 1
    output = capsys.readouterr()
    assert "choose an installed profile explicitly" in output.err
    assert "Traceback" not in output.err


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_explicit_unusable_wireless_profile_is_not_substituted(
    tmp_path, monkeypatch, capsys, extra
):
    from podle.cli import main

    (tmp_path / "sakura.toml").write_text(
        'theme = "sakura_frost"\n[wireless]\ntargets = ["keyboard"]\n'
    )
    (tmp_path / "working.toml").write_text('theme = "sakura_frost"\n')
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    assert main([
        "serve", "sakura", "--duration", "0.01", "--port", "0", *extra
    ]) == 1
    output = capsys.readouterr()
    assert "match no device" in output.err
    assert "Traceback" not in output.err


def test_explicit_broken_profile_is_not_substituted(tmp_path, monkeypatch, capsys):
    from podle.cli import main

    (tmp_path / "broken.toml").write_text('theme = [invalid TOML')
    (tmp_path / "working.toml").write_text('theme = "sakura_frost"\n')
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    assert main(["serve", "broken", "--duration", "0.01", "--port", "0"]) == 1
    output = capsys.readouterr()
    assert "error:" in output.err
    assert "Traceback" not in output.err


@pytest.mark.parametrize("extra", [["missing"], ["--dry-run"]])
def test_empty_catalog_preserves_explicit_and_wireless_validation(tmp_path, monkeypatch, capsys, extra):
    from podle.cli import main

    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    assert main(["serve", "--duration", "0.01", "--port", "0", *extra]) == 1
    assert "choose an installed profile explicitly" in capsys.readouterr().err


def test_http_switch_renders_in_install_tick_without_restart(devices, monkeypatch):
    """The POST acknowledges a live install; that very tick renders it on the same engine/buffers."""
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    engine, frames = ctl.engine, dict(ctl.engine.frames)
    lifecycle, installed, rendered = [], [], []
    ready, frame_ready = threading.Event(), threading.Event()
    real_open, real_close = preview.open, preview.close
    real_install, real_render = ctl._install, engine.render

    def open_output():
        lifecycle.append("open")
        real_open()

    def close_output():
        lifecycle.append("close")
        real_close()

    def install(prep):
        result = real_install(prep)
        installed.append((engine.ticks, threading.get_ident()))
        return result

    def render(t, values, params, out):
        real_render(t, values, params, out)
        if ctl.profile.slug == "glacier-aurora" and not frame_ready.is_set():
            rendered.append((engine.ticks, threading.get_ident()))
            frame_ready.set()

    monkeypatch.setattr(preview, "open", open_output)
    monkeypatch.setattr(preview, "close", close_output)
    monkeypatch.setattr(ctl, "_install", install)
    monkeypatch.setattr(engine, "render", render)
    srv = SiteServer(ctl, preview, port=0)
    thread = threading.Thread(target=ctl.run, kwargs={"on_ready": ready.set})
    try:
        srv.open()
        thread.start()
        assert ready.wait(5)
        status, body = request(srv, "POST", "/api/profile", {"slug": "glacier-aurora"})
        assert status == 200 and json.loads(body)["profile"] == "glacier-aurora"
        assert frame_ready.wait(5)
        assert installed == rendered == [(installed[0][0], thread.ident)]
        assert thread.is_alive() and ctl.engine is engine
        assert lifecycle == ["open"]
        assert all(engine.frames[name] is frame for name, frame in frames.items())
        assert any(frame.any() for frame in frames.values())
        status, body = request(srv, "GET", "/api/profiles")
        assert status == 200
        assert [p["slug"] for p in json.loads(body) if p["active"]] == ["glacier-aurora"]
    finally:
        srv.close()
        engine.stop()
        if thread.ident is not None:
            thread.join(5)
        ctl.close()
    assert not thread.is_alive()
    assert lifecycle == ["open", "close"]


# --- palette editor --------------------------------------------------------------

def _pump(devices):
    return next(d for d in devices if d.kind == "pump")


def test_set_palette_applies_live_and_writes_nothing(devices, profile_files):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    pump = _pump(devices)
    ctl.engine.tick(0.0)
    was = ctl.engine.frames[pump.name].copy()
    before = (profile_files / "sakura.toml").read_bytes()

    ctl.set_palette("sakura", {"cyan": "#FF0000"})

    ctl.engine.tick(0.1)
    now = ctl.engine.frames[pump.name]
    assert now[:, 0].min() > now[:, 1].max() and now[:, 0].min() > now[:, 2].max()
    assert not (now == was).all()
    assert ctl.state()["colors"] == {"white": "#FFF1E6", "pink": "#FF9ED8", "cyan": "#FF0000"}
    assert (profile_files / "sakura.toml").read_bytes() == before
    preview.close()
    ctl.close()


def test_save_palette_is_a_no_op_for_a_profile_with_no_palette_section(devices, tmp_path, monkeypatch):
    """voice-calm has no [palette] at all; Save must not fail just because there's nothing to save."""
    source = profiles_dir()
    (tmp_path / "voice-calm.toml").write_bytes((source / "voice-calm.toml").read_bytes())
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    before = (tmp_path / "voice-calm.toml").read_bytes()
    ctl, preview = make_controller(devices)
    ctl.switch("voice-calm")

    ctl.save_palette("voice-calm")

    assert (tmp_path / "voice-calm.toml").read_bytes() == before
    preview.close()
    ctl.close()


def test_set_palette_rejects_an_unknown_colour(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    with pytest.raises(ValueError, match="gold"):
        ctl.set_palette("sakura", {"gold": "#FFD700"})
    preview.close()
    ctl.close()


def test_set_palette_ignores_a_request_for_a_profile_no_longer_active(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    ctl.switch("glacier-aurora")
    ctl.set_palette("sakura", {"cyan": "#FF0000"})  # a newer switch already won; no error, no effect
    assert ctl.profile.slug == "glacier-aurora"
    preview.close()
    ctl.close()


def test_save_palette_refuses_when_not_the_active_profile(devices, profile_files):
    before = (profile_files / "glacier-aurora.toml").read_bytes()
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    with pytest.raises(ValueError, match="active profile"):
        ctl.save_palette("glacier-aurora")
    assert (profile_files / "glacier-aurora.toml").read_bytes() == before
    preview.close()
    ctl.close()


def test_save_palette_writes_only_the_palette_colours(devices, profile_files):
    frost = profile_files / "sakura.toml"
    frost.write_text(frost.read_text(encoding="utf-8") + '\n[vendor]\nsecret = "keep"\n', encoding="utf-8")
    ctl, preview = make_controller(devices)
    ctl.switch("sakura")
    ctl.set_palette("sakura", {"cyan": "#112233"})

    ctl.save_palette("sakura")

    text = frost.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["palette"]["cyan"] == "#112233"
    assert data["palette"]["white"] == "#FFF1E6"
    assert data["vendor"]["secret"] == "keep"
    assert "# warm white" in text  # a comment on a colour we did not change survives
    preview.close()
    ctl.close()


def test_api_palette_preview_and_save(site, profile_files):
    frost = profile_files / "sakura.toml"
    frost_before = frost.read_bytes()
    glacier_before = (profile_files / "glacier-aurora.toml").read_bytes()

    status, body = request(site, "POST", "/api/palette", {"slug": "sakura", "colors": {"cyan": "#112233"}})
    payload = json.loads(body)
    assert status == 200
    assert payload["colors"] == {"white": "#FFF1E6", "pink": "#FF9ED8", "cyan": "#112233"}
    assert frost.read_bytes() == frost_before  # nothing saved yet

    status, body = request(site, "POST", "/api/save", {"slug": "sakura"})
    payload = json.loads(body)
    assert status == 200 and payload["profile"] == "sakura"
    data = tomllib.loads(frost.read_text(encoding="utf-8"))
    assert data["palette"]["cyan"] == "#112233"
    assert (profile_files / "glacier-aurora.toml").read_bytes() == glacier_before


def test_api_palette_rejects_unknown_colour(site):
    status, body = request(site, "POST", "/api/palette", {"slug": "sakura", "colors": {"gold": "#FFD700"}})
    assert status == 400 and "gold" in json.loads(body)["error"]


def test_api_save_refuses_a_profile_that_is_not_active(site, profile_files):
    status, body = request(site, "POST", "/api/save", {"slug": "glacier-aurora"})
    assert status == 400 and "active profile" in json.loads(body)["error"]


def test_api_save_refuses_an_unsupported_palette_form(site, profile_files):
    frost = profile_files / "sakura.toml"
    frost.write_text(
        'name = "Sakura Frost"\ntheme = "sakura_frost"\nsignals = ["clock"]\n\n'
        '[palette]\nwhite = ["#FFF1E6"]\npink = "#FF9ED8"\ncyan = "#5CE1E6"\n',
        encoding="utf-8",
    )
    before = frost.read_bytes()
    status, body = request(site, "POST", "/api/save", {"slug": "sakura"})
    assert status == 400
    assert frost.read_bytes() == before


@pytest.mark.parametrize("path, body", [
    ("/api/palette", {"slug": "sakura", "colors": {}}),
    ("/api/palette", {"slug": "sakura"}),
    ("/api/palette", {"colors": {"cyan": "#FF0000"}}),
    ("/api/palette", {"slug": "sakura", "colors": {"cyan": 5}}),
    ("/api/palette", {"slug": "sakura", "colors": {"cyan": None}}),
    ("/api/palette", {"slug": "sakura", "colors": {"cyan": ["#FF0000"]}}),
    ("/api/palette", {"slug": "sakura", "colors": {"cyan": "not a colour"}}),
    ("/api/save", {}),
])
def test_api_palette_and_save_reject_bad_input(site, path, body):
    status, _ = request(site, "POST", path, body)
    assert status == 400


# --- fan screens ---------------------------------------------------------------------------------

def test_api_screens_needs_serve_with_screens(site):
    status, body = request(site, "POST", "/api/screens", {"mode": "identify"})
    assert status == 400 and "--screens" in json.loads(body)["error"]
    status, body = request(site, "GET", "/api/state")
    assert json.loads(body)["screens"] is None


def test_api_screens_sets_the_mode_and_reports_each_screen(devices):
    pytest.importorskip("PIL")
    from podle.config import load_screens
    from podle.outputs.tl_lcd import ScreenManager

    ctl, preview = make_controller(devices)
    ctl.screens = ScreenManager(load_screens())  # dry run: DryRunScreenTransport
    ctl.screens.start()
    ctl.switch("sakura")
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        status, body = request(srv, "POST", "/api/screens", {"mode": "identify", "serials": ["E6920940141F0866"]})
        assert status == 200
        for w in ctl.screens.workers.values():
            assert w.wait_idle(5)
        state = json.loads(request(srv, "GET", "/api/state")[1])["screens"]
        by = {s["serial"]: s for s in state["screens"]}
        assert by["E6920940141F0866"]["mode"] == "identify" and by["E6920940141F0866"]["frames"] == 1
        assert by["69F1BC42741E1666"]["mode"] == "off" and by["69F1BC42741E1666"]["frames"] == 0
        assert state["sending"] is False
        status, body = request(srv, "POST", "/api/screens", {"mode": "flash"})
        assert status == 400 and "screen mode" in json.loads(body)["error"]
        status, body = request(srv, "POST", "/api/screens", {"mode": "off", "serials": "all"})
        assert status == 400 and "serials" in json.loads(body)["error"]
    finally:
        srv.close()
        ctl.close()
    assert all(w._thread is None for w in ctl.screens.workers.values())


def test_api_screens_live_writes_need_one_named_screen(devices):
    pytest.importorskip("PIL")
    from podle.config import load_screens
    from podle.outputs.tl_lcd import DryRunScreenTransport, ScreenManager

    made = []

    def factory(serial):
        t = DryRunScreenTransport(serial)
        made.append(t)
        return t

    ctl, preview = make_controller(devices)
    ctl.screens = ScreenManager(load_screens(), send=True, transport_factory=factory)
    ctl.screens.start()
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        status, body = request(srv, "POST", "/api/screens", {"mode": "photo"})
        assert status == 400 and "exactly one screen" in json.loads(body)["error"]
        status, body = request(srv, "POST", "/api/screens", {"mode": "identify", "serials": []})
        assert status == 400
        status, body = request(srv, "POST", "/api/screens", {"mode": "off", "serials": []})
        assert status == 200
        assert not made
    finally:
        srv.close()
        ctl.close()


@pytest.mark.parametrize(("extra", "sending"), [([], True), (["--dry-run"], False)])
def test_serve_screens_send_exactly_when_the_lights_do(extra, sending, monkeypatch, capsys):
    pytest.importorskip("PIL")
    from dataclasses import replace

    from podle.cli import main

    made = []

    def manager(screens, send, sensors=True, library=None, *, cooler_live=False, temporary_image=False):
        from podle.outputs.tl_lcd import DryRunScreenTransport, ScreenManager

        made.append(send)
        assert library is not None  # the site can pick each screen's picture
        assert cooler_live
        return ScreenManager(  # never real USB in a test
            [replace(s, usb_serial=None) for s in screens], send=send, cooler_live=cooler_live,
            transport_factory=DryRunScreenTransport, library=library,
        )

    monkeypatch.setattr("podle.cli.WirelessOutput", recording_wireless([]))
    monkeypatch.setattr("podle.cli._screen_manager", manager)
    assert main(["serve", "sakura", "--screens", "--duration", "0.01", "--port", "0", *extra]) == 0
    assert made == [sending]
    out = capsys.readouterr().out
    assert "screens -> 3 fan screen(s), 0 restored" in out
    assert ("cooler screen -> unavailable: Connect the cooler" if sending else "cooler screen -> dry run") in out


def test_serve_without_screens_drives_none(monkeypatch):
    from podle.cli import main

    monkeypatch.setattr("podle.cli.WirelessOutput", recording_wireless([]))
    monkeypatch.setattr("podle.cli._screen_manager", lambda *a, **kw: pytest.fail("screens started unasked"))
    assert main(["serve", "sakura", "--duration", "0.01", "--port", "0"]) == 0


# --- light switches (groups and single devices) -----------------------------------

def test_a_group_or_device_switched_off_goes_dark_and_comes_back_at_its_brightness(devices):
    m = Masters(devices)
    frames = {d.name: np.full((d.led_count, 3), 200, np.uint8) for d in devices}
    m.set_light(group="strimer", brightness=0.5)
    m.set_light(group="strimer", on=False)
    m.apply(frames)
    for d in devices:
        assert (frames[d.name] == (0 if d.kind == "strimer" else 200)).all(), d.name

    for f in frames.values():
        f.fill(200)
    m.set_light(group="strimer", on=True)
    m.apply(frames)
    for d in devices:
        assert (frames[d.name] == (100 if d.kind == "strimer" else 200)).all(), d.name

    for f in frames.values():
        f.fill(200)
    m.set_light(device="gpu-strimer", on=False)
    m.set_light(device="bottom-fans", brightness=0.25)
    m.apply(frames)
    assert (frames["GPU strimer"] == 0).all()
    assert (frames["24-pin strimer"] == 100).all()
    assert (frames["bottom fans"] == 50).all()
    assert (frames["rear fans"] == 200).all()


def test_a_light_switch_never_outlasts_the_power_switch(devices):
    m = Masters(devices)
    frames = {d.name: np.full((d.led_count, 3), 200, np.uint8) for d in devices}
    m.set_light(device="hs-ii-s1", on=True, brightness=1.0)
    m.set_power(False)
    m.apply(frames)
    assert all((f == 0).all() for f in frames.values())


def test_every_device_in_devices_toml_has_a_light_switch(devices):
    lights = Masters(devices).lights({"bottom fans": "not bound in L-Connect (78:f3:ae:72:ab:3c)"})
    assert set(lights["groups"]) == {"fans", "strimer", "pump"}
    assert {i: d["name"] for i, d in lights["devices"].items()} == {
        "rear-fans": "rear fans", "side-fans": "side fans", "gpu-strimer": "GPU strimer",
        "bottom-fans": "bottom fans", "24-pin-strimer": "24-pin strimer", "hs-ii-s1": "HS II S1",
    }
    assert lights["groups"]["strimer"]["devices"] == ["gpu-strimer", "24-pin-strimer"]
    assert lights["devices"]["bottom-fans"]["unavailable"].startswith("not bound")
    assert lights["devices"]["rear-fans"] == {
        "name": "rear fans", "group": "fans", "on": True, "brightness": 1.0, "unavailable": None,
    }


@pytest.mark.parametrize("kw", [
    {},
    {"on": True},
    {"group": "fans"},
    {"group": "keyboard", "on": True},
    {"device": "no-such-device", "on": True},
    {"group": "fans", "device": "rear-fans", "on": True},
    {"group": "fans", "on": 1},
    {"group": "fans", "on": "off"},
    {"group": "fans", "brightness": "half"},
    {"group": "fans", "brightness": True},
    {"group": "fans", "brightness": float("nan")},
])
def test_a_light_switch_refuses_what_it_cannot_mean(devices, kw):
    m = Masters(devices)
    with pytest.raises(ValueError):
        m.set_light(**kw)
    assert m.lights() == Masters(devices).lights()


def test_a_reader_of_the_light_switches_is_never_edited_underneath_it(devices):
    m = Masters(devices)
    groups, on, devs = m.groups, m.groups_on, m.devices_on
    m.set_light(group="fans", on=False, brightness=0.3)
    m.set_light(device="gpu-strimer", on=False)
    m.set(groups={"pump": 0.2})
    assert groups == {"fans": 1.0, "strimer": 1.0, "pump": 1.0}
    assert on == {"fans": True, "strimer": True, "pump": True}
    assert all(devs.values())


def test_api_lights_switches_one_group_and_one_device(site):
    ctl = site.controller
    status, body = request(site, "POST", "/api/lights", {"group": "strimer", "on": False})
    state = json.loads(body)
    assert status == 200 and state["lights"]["groups"]["strimer"]["on"] is False
    ctl.engine.tick(1.0)
    frames = ctl.engine.frames
    assert not frames["GPU strimer"].any() and not frames["24-pin strimer"].any()
    assert frames["rear fans"].any()

    status, body = request(site, "POST", "/api/lights", {"device": "rear-fans", "brightness": 0.4})
    state = json.loads(body)
    assert status == 200 and state["lights"]["devices"]["rear-fans"]["brightness"] == 0.4
    status, body = request(site, "GET", "/api/state")
    assert json.loads(body)["lights"]["groups"]["strimer"]["on"] is False


@pytest.mark.parametrize("body", [
    {},
    {"group": "keyboard", "on": False},
    {"device": "no-such-device", "on": False},
    {"device": ["rear-fans"], "on": False},
    {"group": "fans", "on": "false"},
])
def test_api_lights_rejects_bad_input(site, body):
    status, _ = request(site, "POST", "/api/lights", body)
    assert status == 400


def test_a_light_switch_reaches_the_wireless_loop(devices):
    """A Home Assistant switch is only real if the uploaded loop goes dark, not just the preview."""
    ctl, _ = make_controller(devices)
    ctl.switch("cyberpunk")
    w = dry_wireless(devices, ctl.theme, ctl.loop_render, ctl.wireless_params())
    ctl.attach_wireless(w)
    uploads = {}
    stub_encode(w, uploads)
    w.open()
    try:
        ctl.set_light(group="strimer", on=False)
        w.upload_current()
        assert set(uploads) == {d.name for d in devices}
        assert not uploads["GPU strimer"].any() and not uploads["24-pin strimer"].any()
        assert uploads["bottom fans"].any() and uploads["HS II S1"].any()

        # A profile switch renders its first loop off the engine thread: the switches hold there too.
        ctl.set_light(device="bottom-fans", on=False)
        uploads.clear()
        ctl.switch("neon-runner")
        assert set(uploads) == {d.name for d in devices}
        assert not uploads["GPU strimer"].any() and not uploads["bottom fans"].any()
        assert uploads["rear fans"].any() and uploads["HS II S1"].any()
    finally:
        w.close()
        ctl.close()


def test_cyberpunk_lights_and_moves_every_device_including_both_strimers(devices):
    """The Cyberpunk profile drives every light in devices.toml - fans, both Strimers and the pump
    ring - and every one of them visibly moves in the uploaded loop, music or not."""
    ctl, _ = make_controller(devices)
    ctl.switch("cyberpunk")
    assert "targets" not in ctl.profile.wireless  # no target list: every device is driven
    w = dry_wireless(devices, ctl.theme, ctl.loop_render, ctl.wireless_params())
    ctl.attach_wireless(w)
    uploads = {}
    stub_encode(w, uploads)
    w.open()
    try:
        # A quiet room: the stub audio signal plays music, so silence it the way the real one reports it.
        ctl.engine.signal_values.update(level=0.0, beat=0.0, bpm=0.0, bpm_conf=0.0, silent=1.0)
        w.upload_current()
        assert set(uploads) == {d.name for d in devices}
        for name, loop in uploads.items():
            lum = loop.astype(np.float32).mean(axis=2)
            assert loop.max() >= 96, f"{name} is too dim to read as lit"
            assert np.ptp(lum, axis=0).mean() >= 15, f"{name} barely changes over the loop"
    finally:
        w.close()
        ctl.close()


@pytest.mark.parametrize("kind", ["profile", "react"])
def test_an_installed_choice_is_kept_when_the_next_request_fails(devices, monkeypatch, kind):
    ctl, _ = make_controller(devices)
    saved = []
    ctl.switch("sakura")
    ctl.set_react("music")
    ctl.save_profile = saved.append
    first, second = {"profile": ((ctl.switch, "cyberpunk"), (ctl.switch, "missing")),
                     "react": ((ctl.set_react, "off"), (ctl.set_react, "voice"))}[kind]
    errors = []
    before = ctl._requests[kind]
    later = threading.Thread(target=_capture_error, args=(errors, *second))
    install = ctl._install

    def install_with_a_request_waiting(prep):
        monkeypatch.setattr(ctl, "_install", install)

        def fail(name):
            raise RuntimeError("no feed")

        ctl._make_signal = fail
        later.start()
        deadline = time.monotonic() + 2
        while ctl._requests[kind] < before + 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        return install(prep)

    monkeypatch.setattr(ctl, "_install", install_with_a_request_waiting)
    try:
        first[0](first[1])
        later.join(2)
        assert len(errors) == 1
        if kind == "profile":
            assert saved == ["cyberpunk"]
        else:
            ctl._make_signal = stub_signals(None)
            ctl.switch("pink-nebula")
            assert ctl.state()["react"]["mode"] == "off"
    finally:
        ctl.close()
