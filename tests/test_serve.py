"""`illuminate serve`: masters, live profile swaps, the HTTP API. Nothing touches USB or real audio."""

import gc
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
import tracemalloc
import urllib.request

import numpy as np
import pytest

from podle.config import list_profiles, profiles_dir
from podle.control import Controller, Masters
from podle.outputs.preview import PreviewOutput
from podle.outputs.wireless import (
    WirelessCoverageError,
    WirelessOutput,
    WirelessPartialUploadError,
    WirelessUploadError,
)
from podle.serve import SiteServer
from podle.signals import make_signal
from podle.signals.fake_audio import FakeAudio
from podle.themes import load_theme
from podle.wireless.transport import DryRunTransport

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
    kwargs["rf_devices"] = fake_registry(devices)
    kwargs.setdefault("transport_factory", DryRunTransport)
    kwargs["settle_s"] = 0.0
    out = WirelessOutput(devices, *args, **kwargs)
    out._upload_device = lambda *args: None
    return out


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


# --- controller ----------------------------------------------------------------

def test_switch_swaps_signals(devices):
    made = []
    ctl, preview = make_controller(devices, made)
    preview.open()
    try:
        ctl.switch("sakura-music")  # clock + audio
        assert ctl.profile.slug == "sakura-music"
        audio = next(s for s in made if s.name == "audio")
        assert audio.started == 1 and audio in ctl.engine.signals
        ctl.engine.tick(0.1)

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
    ctl.switch("sakura-frost")
    ctl._render = lambda t, v, p, f: seen.append(t)
    ctl.set_masters(speed=2.0)
    for t in (0.0, 1.0, 2.0):
        ctl.engine.tick(t)
    assert seen == [0.0, 2.0, 4.0]
    ctl.close()


def test_switch_while_running_applies_on_engine_thread(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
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
    ctl.switch("sakura-frost")
    prepared = []
    real = ctl._prepare
    ctl._prepare = lambda slug: prepared.append(slug) or real(slug)
    threads = []
    with ctl._lock:  # a switch is "in progress"; queue three more behind it, in order
        for i, slug in enumerate(["glacier-aurora", "sakura-music", "cyberpunk"]):
            th = threading.Thread(target=ctl.switch, args=(slug,))
            th.start()
            threads.append(th)
            while ctl._switch_gen < 2 + i:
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
            for _ in range(30):
                t += 1 / 30
                ctl.engine.tick(t)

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
    ctl.switch("sakura-hydroshift")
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

    def upload_device(device, rf, interval, loop):
        upload_started.set()
        assert ctl.profile.slug == "sakura-hydroshift"
        assert release_upload.wait(5)
        uploaded.append(device.name)

    monkeypatch.setattr(w, "_upload_device", upload_device)
    error = []
    thread = threading.Thread(target=lambda: _capture_error(error, ctl.switch, "sakura-frost"))
    thread.start()
    try:
        assert upload_started.wait(5)
        assert ctl.profile.slug == "sakura-hydroshift"
        ticks = ctl.engine.ticks
        ctl.engine.tick(0.1)
        assert ctl.engine.ticks == ticks + 1
        assert ctl.profile.slug == "sakura-hydroshift"
        release_upload.set()
        thread.join(5)
        assert not thread.is_alive() and not error
        all_names = {d.name for d in devices}
        assert ctl.profile.slug == "sakura-frost"
        assert set(uploaded) == all_names
        assert {d.name for d in w.devices} == set(w.rf) == set(w.buf.data) == all_names

        previous = (ctl.profile, ctl.theme, ctl.params, w.devices, w.rf, w.buf)
        removed = sorted(d.name for d in devices if d.kind == "fans")
        with pytest.raises(WirelessCoverageError) as exc:
            ctl.switch("sakura-hydroshift")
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
    ctl.switch("sakura-hydroshift")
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
        ctl.switch("sakura-frost")
        assert ctl.profile.slug == "sakura-frost"
        assert render_threads == [thread.ident]
        assert wait_threads == upload_threads == [caller]
    finally:
        ctl.engine.stop()
        thread.join(5)
        ctl.close()
        assert not thread.is_alive()


def test_wireless_upload_failure_keeps_previous_profile_active(devices, monkeypatch):
    ctl, _ = make_controller(devices)
    ctl.switch("sakura-hydroshift")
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

    def fail_partway(device, rf, interval, loop):
        if device.name == devices[failed_index].name:
            raise OSError("forced upload failure")
        applied.append(device.name)

    monkeypatch.setattr(w, "_upload_device", fail_partway)
    try:
        with pytest.raises(WirelessPartialUploadError) as exc:
            ctl.switch("sakura-frost")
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

        def fail_before_first(device, rf, interval, loop):
            raise OSError("forced clean upload failure")

        monkeypatch.setattr(w, "_upload_device", fail_before_first)
        with pytest.raises(WirelessUploadError) as clean_exc:
            ctl.switch("sakura-hydroshift")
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

        def succeed(device, rf, interval, loop):
            completed.append(device.name)
            if len(completed) == len(w.devices):
                uploaded.set()

        monkeypatch.setattr(w, "_upload_device", succeed)
        ctl.switch("sakura-hydroshift")
        assert ctl.profile.slug == "sakura-hydroshift"
        assert not w.suspended
        assert completed == [d.name for d in w.devices]
        assert len(transport.packets) > blocked_packets

        completed.clear()
        uploaded.clear()
        packets_after_reapply = len(transport.packets)
        ctl.engine.signal_values["bpm"] = 140.0
        now[0] += max(w.refresh_s, w.lcd_interval) + 1.0
        w.send({})
        assert uploaded.wait(5)
        assert completed == [d.name for d in w.devices]
        assert len(transport.packets) > packets_after_reapply
    finally:
        w.close()
        ctl.close()


def test_wireless_lcd_failure_prevents_activation(devices, tmp_path, monkeypatch):
    ctl, _ = make_controller(devices)
    ctl.switch("sakura-hydroshift")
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
    source = profiles_dir() / "sakura-hydroshift.toml"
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
    ctl.switch("sakura-hydroshift")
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
    ctl.switch("sakura-frost")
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
            ctl.switch("sakura-music")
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
    ctl.switch("sakura-frost")
    previous = ctl.profile
    monkeypatch.setattr("podle.control.APPLY_TIMEOUT_S", 0.01)
    ctl._running = True
    try:
        with pytest.raises(RuntimeError, match="didn't apply"):
            ctl.switch("sakura-music")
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
    ctl.switch("sakura-frost")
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
    thread = threading.Thread(target=lambda: _capture_error(error, ctl.switch, "sakura-music"))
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
    ctl.switch("sakura-hydroshift")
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
    ctl.switch("sakura-frost")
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
    assert [p["slug"] for p in active] == ["sakura-frost"]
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
    ctl.switch("sakura-hydroshift")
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

    def fail_upload(device, rf, interval, loop):
        if uploaded:
            raise OSError("failed")
        uploaded.append(device.name)

    monkeypatch.setattr(w, "_upload_device", fail_upload)
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        status, body = request(srv, "POST", "/api/profile", {"slug": "sakura-frost"})
        error = json.loads(body)["error"]
        assert status == 500
        assert "WirelessPartialUploadError" in error
        assert "did NOT complete" in error
        assert all(d.name in error for d in devices)
        status, body = request(srv, "GET", "/api/state")
        state = json.loads(body)
        assert status == 200 and state["profile"] == "sakura-hydroshift"
        assert set(state["wireless"]["devices"]) == {d.name for d in devices if d.kind in {"pump", "strimer"}}
    finally:
        srv.close()
        w.close()
        preview.close()
        ctl.close()


def test_api_refuses_profile_that_would_drop_wireless_devices(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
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
        status, body = request(srv, "POST", "/api/profile", {"slug": "sakura-hydroshift"})
        error = json.loads(body)["error"]
        assert status == 400
        assert all(name in error for name in removed)
        assert transport.count == before_packets
        status, body = request(srv, "GET", "/api/state")
        state = json.loads(body)
        assert status == 200 and state["profile"] == "sakura-frost"
        assert set(state["wireless"]["devices"]) == {d.name for d in devices}
        status, body = request(srv, "GET", "/api/profiles")
        assert [p["slug"] for p in json.loads(body) if p["active"]] == ["sakura-frost"]
    finally:
        srv.close()
        w.close()
        preview.close()
        ctl.close()


@pytest.mark.parametrize("path, body", [
    ("/api/profile", {"slug": "no-such-profile"}),
    ("/api/profile", {}),
    ("/api/masters", {"groups": {"keyboard": 1}}),
    ("/api/masters", {"groups": [1]}),
    ("/api/power", {}),
    ("/api/power", {"on": 1}),
    ("/api/power", {"on": "off"}),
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
    assert {"pink-nebula", "sakura-frost", "glacier-aurora"} <= set(state["profiles"])
    assert state["profile"] in state["profiles"]


@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.example"},
    {"Host": "evil.example:8765"},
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
def lan_site(devices):
    """`illuminate serve --host 0.0.0.0` as the docs tell Home Assistant users to run it."""
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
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
    """Browsing to http://podleputer:8765 must explain the refusal, not just say "forbidden"."""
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
    for slug in ("sakura-frost", "glacier-aurora"):
        (tmp_path / f"{slug}.toml").write_bytes((source / f"{slug}.toml").read_bytes())
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    return tmp_path


def test_api_discovers_new_profiles_at_request_time(site, profile_files):
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200 and len(json.loads(body)) == 2
    (profile_files / "new-profile.toml").write_text('name = "New profile"\ntheme = "sakura_frost"\n')
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200
    assert {p["slug"] for p in json.loads(body)} == {"sakura-frost", "glacier-aurora", "new-profile"}
    status, body = request(site, "POST", "/api/profile", {"slug": "new-profile"})
    assert status == 200 and json.loads(body)["profile"] == "new-profile"


def test_api_empty_catalog_keeps_running_profile(site, profile_files):
    for path in profile_files.glob("*.toml"):
        path.unlink()
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200 and json.loads(body) == []
    assert site.controller.state()["profile"] == "sakura-frost"


@pytest.mark.parametrize("slug", ["broken", "sakura-frost"])
def test_api_malformed_profile_does_not_break_catalog_or_active_state(site, profile_files, slug):
    (profile_files / f"{slug}.toml").write_text('theme = [invalid TOML')
    status, body = request(site, "GET", "/api/profiles")
    profiles = {p["slug"]: p for p in json.loads(body)}
    assert status == 200
    assert profiles[slug]["error"] and profiles[slug]["palette"] == {}
    assert profiles["sakura-frost"]["active"]  # loaded state survives a bad edit on disk
    assert "error" not in profiles["glacier-aurora"]
    status, body = request(site, "POST", "/api/profile", {"slug": slug})
    assert status == 400 and json.loads(body)["error"]
    assert site.controller.state()["profile"] == "sakura-frost"
    status, _ = request(site, "POST", "/api/profile", {"slug": "glacier-aurora"})
    assert status == 200  # a broken file never prevents selecting another profile


def test_api_state_only_offers_profiles_that_can_be_selected(site, profile_files):
    (profile_files / "broken.toml").write_text('theme = [invalid TOML')
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200 and any(p["slug"] == "broken" and p["error"] for p in json.loads(body))

    status, body = request(site, "GET", "/api/state")
    offered = json.loads(body)["profiles"]
    assert status == 200 and "sakura-frost" in offered
    assert "broken" not in offered  # the HA select binds its options to this list
    status, _ = request(site, "POST", "/api/profile", {"slug": "broken"})
    assert status == 400  # which is exactly what offering it would have led to


def test_api_state_still_offers_the_active_profile_when_its_file_breaks(site, profile_files):
    """The HA select binds its state to `profile` and its options to `profiles`, so the two can't disagree."""
    (profile_files / "sakura-frost.toml").write_text('theme = [invalid TOML')
    status, body = request(site, "GET", "/api/state")
    state = json.loads(body)
    assert status == 200 and state["profile"] == "sakura-frost"
    assert state["profile"] in state["profiles"]  # else HA rejects the state as an invalid option
    assert "glacier-aurora" in state["profiles"]


def test_api_profile_disappearing_after_listing_leaves_active_unchanged(site, profile_files):
    status, body = request(site, "GET", "/api/profiles")
    assert status == 200 and any(p["slug"] == "glacier-aurora" for p in json.loads(body))
    (profile_files / "glacier-aurora.toml").unlink()
    status, body = request(site, "POST", "/api/profile", {"slug": "glacier-aurora"})
    assert status == 400 and "no profile" in json.loads(body)["error"]
    status, body = request(site, "GET", "/api/state")
    assert status == 200 and json.loads(body)["profile"] == "sakura-frost"


@pytest.mark.parametrize(
    ("extra", "expected_send"),
    [
        ([], [True]),
        (["--preview-only"], []),
        (["--dry-run"], [False]),
    ],
)
def test_serve_output_modes(
    extra, expected_send, monkeypatch, capsys, lconnect_running, sender_dongle
):
    """The three documented serve modes (docs/setup.md): real lights, preview only, dry run."""
    from podle.cli import main

    calls = []
    monkeypatch.setattr("podle.cli.WirelessOutput", recording_wireless(calls))
    monkeypatch.setattr(sys, "platform", "win32")
    assert main(["serve", "--duration", "0.01", "--port", "0", *extra]) == 0
    assert calls == expected_send
    output = capsys.readouterr().out
    if expected_send == [True]:
        assert "SENDING to hardware" in output
    elif expected_send == [False]:
        assert "dry run" in output
    else:
        assert "wireless ->" not in output


def test_serve_refuses_both_mode_flags_at_once():
    from podle.cli import main

    with pytest.raises(SystemExit) as exit_info:
        main(["serve", "--preview-only", "--dry-run", "--duration", "0.01", "--port", "0"])
    assert exit_info.value.code == 2


@pytest.mark.parametrize("extra", [[], ["--preview-only"], ["--dry-run"]])
def test_serve_keeps_the_control_api_unelevated(
    extra, monkeypatch, elevated_handoffs, lconnect_running, sender_dongle
):
    """The Home Assistant command of docs/home-assistant.md: only the handoff may be privileged.

    The API answers from this very process, so nothing relaunched the site behind a UAC prompt,
    and the only privileged work the whole run asks for is the one L-Connect handoff.
    """
    import podle.serve
    from podle.cli import main

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(sys, "platform", "win32")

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
    assert elevated_handoffs == ([] if extra else [os.getpid()])


def test_no_handoff_and_no_consent_when_lconnect_is_not_running(monkeypatch, elevated_handoffs):
    """Nothing to hand over means nothing to elevate for: an uninstalled L-Connect never prompts.

    `UsbTransport.open` already treats this same probe as authoritative for taking the dongle.
    """
    from podle.cli import main

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("podle.wireless.transport.running_lconnect_processes", list)
    assert main(["serve", "--duration", "0.01", "--port", "0"]) == 0
    assert elevated_handoffs == []


def test_a_run_with_no_dongle_leaves_lconnect_where_it_found_it(
    monkeypatch, capsys, elevated_handoffs, lconnect_running
):
    """docs/setup.md frames the consent prompt as the price of driving the lights, so a run that
    has nothing to drive must not charge it.

    The dongle is unplugged, which `UsbTransport.open` would only discover once L-Connect was
    already down: by then the user has answered a UAC prompt, their fan and pump curves are
    paused, and L-Connect gets relaunched - all for a run that could never have worked.
    Senders are countable while L-Connect still owns them, so this is knowable beforehand.
    """
    from podle.cli import main
    from podle.wireless.transport import UsbTransport

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(UsbTransport, "list_senders", classmethod(lambda cls, *a, **k: []))
    monkeypatch.setattr(
        "podle.control.Controller.run",
        lambda *a, **k: pytest.fail("a run with no dongle must never reach the engine"),
    )
    assert main(["serve", "--duration", "0.01", "--port", "0"]) == 1
    assert "no RF sender dongle found" in capsys.readouterr().err
    assert elevated_handoffs == []


def test_second_serve_is_refused_before_it_can_touch_the_dongle(monkeypatch, capsys):
    """CLAUDE.md: never run our wireless output and L-Connect at once, so never two serves."""
    import podle.cli
    from podle.cli import _only_one_serve, main

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "podle.cli._lconnect_handoff",
        lambda enabled: pytest.fail("a refused serve must not reach the handoff"),
    )
    with _only_one_serve(True):
        assert main(["serve", "--duration", "0.01", "--port", "0"]) == 1
    assert "already running" in capsys.readouterr().err
    with _only_one_serve(True):  # the holder let go, so the next serve may have it
        assert podle.cli._SERVE_LOCK.exists()


@pytest.mark.parametrize("extra", [["--preview-only"], ["--dry-run"]])
def test_hardware_free_serves_run_beside_a_live_one(extra, monkeypatch):
    """docs/setup.md: the guard is about the dongle, which neither of these modes ever reaches.

    Trying profiles in the browser while the real lights run is an invited workflow, so only the
    run that really sends - the one that hands L-Connect over and owes it a restore - is exclusive.
    """
    from podle.cli import _only_one_serve, main

    handoffs = []
    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("podle.cli._lconnect_handoff", lambda enabled: handoffs.append(enabled))
    with _only_one_serve(True):  # a live real-lights serve already holds the lights
        assert main(["serve", "--duration", "0.01", "--port", "0", *extra]) == 0
    assert handoffs == [False]


def test_serve_releases_the_lock_when_setup_raises(monkeypatch, capsys):
    """A run that dies before the engine must not lock every later serve out of this process."""
    from podle.cli import _only_one_serve, main

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "podle.cli.load_devices", lambda: (_ for _ in ()).throw(ValueError("devices.toml: no [[device]] entries"))
    )
    assert main(["serve", "--duration", "0.01", "--port", "0"]) == 1
    assert "no [[device]] entries" in capsys.readouterr().err
    with _only_one_serve(True):
        pass


def test_ctrl_c_while_waiting_on_the_handoff_stops_cleanly(
    monkeypatch, capsys, lconnect_running, sender_dongle
):
    """Consent and the handshake are blocking, so Ctrl+C there is a stop, never a traceback."""
    from podle.cli import main

    def interrupted(ready, failure, pid):
        raise KeyboardInterrupt

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("podle.cli._start_elevated_handoff", interrupted)
    monkeypatch.setattr(
        "podle.control.Controller.run",
        lambda *a, **k: pytest.fail("an interrupted startup must not open the dongle"),
    )
    assert main(["serve", "--duration", "0.01", "--port", "0"]) == 0
    assert "Traceback" not in capsys.readouterr().err


def test_handoff_failure_leaves_the_site_closed(
    monkeypatch, capsys, lconnect_running, sender_dongle
):
    """Fail-closed: the helper could not take the dongle, so nothing is served and nothing drives."""
    import podle.serve
    from podle.cli import main

    def stop_fails(ready, failure, pid):
        failure.write_text("Cannot find any service with service name 'LConnectService'.")

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("podle.cli._start_elevated_handoff", stop_fails)
    monkeypatch.setattr(
        podle.serve.SiteServer, "open",
        lambda self: pytest.fail("the site must not open when the handoff failed"),
    )
    monkeypatch.setattr(
        "podle.control.Controller.run",
        lambda *a, **k: pytest.fail("the engine must not open the dongle L-Connect still holds"),
    )
    assert main(["serve", "--duration", "0.01", "--port", "0"]) == 1
    assert "LConnectService" in capsys.readouterr().err


def test_handoff_handshake_reports_ownership_or_the_reason_it_failed(tmp_path):
    """The handshake: ready means the helper owns L-Connect, error.txt means it never did."""
    from podle.cli import _await_handoff

    ready, failure = tmp_path / "ready", tmp_path / "error.txt"
    with pytest.raises(RuntimeError) as waited:
        _await_handoff(ready, failure, timeout=0.2)
    assert "no answer" in str(waited.value)

    failure.write_text("  Access is denied.  ")
    with pytest.raises(RuntimeError) as refused:
        _await_handoff(ready, failure, timeout=0.2)
    assert "Access is denied." in str(refused.value)

    ready.touch()  # ready wins: the stop succeeded, whatever an earlier attempt left behind
    _await_handoff(ready, failure, timeout=0.2)


def test_handoff_launch_failure_names_a_reason_not_the_command(
    tmp_path, monkeypatch, real_elevated_handoff
):
    """docs/setup.md promises a printed reason; a CalledProcessError's str() is the whole argv."""
    monkeypatch.setattr("podle.cli._POWERSHELL", (sys.executable, "-c", "import sys; sys.exit(3)"))
    with pytest.raises(RuntimeError) as failed:
        real_elevated_handoff(tmp_path / "ready", tmp_path / "error.txt", os.getpid())
    message = str(failed.value)
    assert message == "couldn't stop L-Connect: powershell exited 3"
    assert "EncodedCommand" not in message


PS_LITERAL = re.compile(r"'(?:[^']|'')*'")


def ps_literal_after(script, option):
    """Read back one single-quoted PowerShell argument: '' inside a literal means one apostrophe."""
    literal = PS_LITERAL.match(script, script.index(option) + len(option) + 1).group()
    return literal[1:-1].replace("''", "'")


@pytest.mark.parametrize("folder", ["handoff", "o'brien"])
def test_handoff_script_quotes_every_path_it_is_given(tmp_path, folder):
    """%TEMP% carries the account name, and `O'Brien` would otherwise end the literal early."""
    from podle.cli import _handoff_script

    ready, failure = tmp_path / folder / "ready", tmp_path / folder / "error.txt"
    script = _handoff_script(ready, failure, os.getpid())
    assert ps_literal_after(script, "-LiteralPath") == str(failure)
    assert ps_literal_after(script, "-ItemType File -Path") == str(ready)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows has the PowerShell parser")
@pytest.mark.parametrize("folder", ["handoff", "o'brien"])
def test_handoff_script_is_valid_powershell(tmp_path, folder):
    """The generated script is a PowerShell contract; PowerShell's own parser is the oracle."""
    from podle.cli import _handoff_script

    script = tmp_path / "handoff.ps1"
    home = tmp_path / folder
    script.write_text(_handoff_script(home / "ready", home / "error.txt", os.getpid()))
    check = (
        "$errors = $null\n"
        f"[System.Management.Automation.Language.Parser]::ParseFile('{script}', [ref]$null,"
        " [ref]$errors) | Out-Null\n"
        "if ($errors.Count) { $errors | Out-String; exit 1 }\n"
    )
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", check],
        capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="the handoff script only runs on Windows")
@pytest.mark.parametrize("handshake", ["kept", "deleted-by-the-parent"])
def test_handoff_always_restores_once_the_stop_succeeded(tmp_path, monkeypatch, handshake):
    """docs/setup.md: past the stop, L-Connect comes back however the run ends.

    Ctrl+C while the stop is still running unwinds the parent's `TemporaryDirectory`, so the
    helper can meet a handshake directory that no longer exists. Only the two service payloads
    are substituted - the control flow around them is the shipped one, and it must still restore
    every step even when the first of them fails.
    """
    from podle.cli import _handoff_script

    restored = tmp_path / "restored"
    monkeypatch.setattr("podle.cli._LCONNECT_STOP", "\nStart-Sleep -Milliseconds 100\n")
    monkeypatch.setattr(
        "podle.cli._LCONNECT_RESTORE",
        "\nStart-Service NoSuchPodleService -ErrorAction Continue\n"
        f"Set-Content -LiteralPath '{restored}' -Value lights-back\n",
    )
    home = tmp_path / handshake
    if handshake == "kept":
        home.mkdir()
    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    try:
        script = tmp_path / "handoff.ps1"
        script.write_text(_handoff_script(home / "ready", home / "error.txt", parent.pid))
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(script)],
            capture_output=True, text=True, timeout=120,
        )
    finally:
        parent.wait()
    assert restored.read_text().strip() == "lights-back"


@pytest.mark.skipif(sys.platform != "win32", reason="the handoff script only runs on Windows")
@pytest.mark.parametrize("reportable", [True, False])
def test_half_done_stop_puts_back_what_it_already_took_down(tmp_path, monkeypatch, reportable):
    """docs/setup.md: L-Connect comes back if it was this run that stopped it - a half-stop too.

    `Stop-Service LConnectServiceWatcher` succeeds, `Stop-Service LConnectService` then throws:
    the watcher must not be left down with the curves paused. Reporting the reason is only
    best-effort, so a handshake directory that is already gone cannot cost the restore either.
    """
    from podle.cli import _handoff_script

    restored = tmp_path / "restored"
    monkeypatch.setattr(
        "podle.cli._LCONNECT_STOP", "\nStop-Service NoSuchPodleService\n",
    )
    monkeypatch.setattr(
        "podle.cli._LCONNECT_RESTORE",
        "\nStart-Service NoSuchPodleService -ErrorAction Continue\n"
        f"Set-Content -LiteralPath '{restored}' -Value lights-back\n",
    )
    home = tmp_path / "handshake"
    if reportable:
        home.mkdir()
    script = tmp_path / "handoff.ps1"
    script.write_text(_handoff_script(home / "ready", home / "error.txt", os.getpid()))
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script)],
        capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 1
    assert restored.read_text().strip() == "lights-back"
    assert (home / "error.txt").exists() is reportable


FAKE_LCONNECT_CMDLETS = r"""
function Get-Service {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$Name)
    if ($PodleServices.ContainsKey($Name)) {
        [pscustomobject]@{ Name = $Name; Status = $PodleServices[$Name] }
    }
}
function Stop-Service {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$Name)
    if ($PodleStuck -contains $Name) { throw "service '$Name' is stuck in StopPending" }
    Add-Content -LiteralPath $PodleLog -Value "stop-service:$Name"
}
function Start-Service {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$Name)
    Add-Content -LiteralPath $PodleLog -Value "start-service:$Name"
}
function Get-Process {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$Name)
    $PodleProcesses | Where-Object { $_.ProcessName -like $Name }
}
function Stop-Process {
    [CmdletBinding()] param([int]$Id, [switch]$Force)
    if ($PodleVanished -contains $Id) {
        Add-Content -LiteralPath $PodleLog -Value "stop-process-missed:$Id"
        throw "Cannot find a process with the process identifier $Id."
    }
    Add-Content -LiteralPath $PodleLog -Value "stop-process:$Id"
}
function Start-Process {
    [CmdletBinding()] param([Parameter(Position = 0)][string]$FilePath)
    Add-Content -LiteralPath $PodleLog -Value "start-process:$FilePath"
}
function Start-Sleep { [CmdletBinding()] param([int]$Seconds, [int]$Milliseconds) }
function Wait-Process { [CmdletBinding()] param([int]$Id) }
"""


def fake_lconnect_world(log, services, processes, stuck=(), vanished=()):
    """A session where L-Connect's services and processes are recording stand-ins.

    PowerShell resolves functions ahead of cmdlets, so prefixing this to the shipped script runs
    its real control flow against a machine state we choose - no service and no process is
    touched, and `log` ends up with the takedowns and restores it asked for, in order.
    `stuck` services refuse to stop; `vanished` process ids are gone by the time the kill lands.
    """
    from podle.cli import _ps_literal

    return (
        f"$PodleLog = {_ps_literal(log)}\n"
        + "$PodleServices = @{ "
        + "; ".join(f'"{name}" = "{status}"' for name, status in services.items())
        + " }\n$PodleProcesses = @("
        + ", ".join(f'[pscustomobject]@{{ Id = {pid}; ProcessName = "{n}" }}' for pid, n in processes)
        + ")\n$PodleStuck = @("
        + ", ".join(f'"{name}"' for name in stuck)
        + ")\n$PodleVanished = @("
        + ", ".join(str(pid) for pid in vanished)
        + ")\n"
        + FAKE_LCONNECT_CMDLETS
    )


@pytest.mark.skipif(sys.platform != "win32", reason="the handoff script only runs on Windows")
def test_partial_stop_leaves_a_window_it_never_closed_alone(tmp_path):
    """docs/setup.md: only what this run stopped comes back, and the window was never stopped.

    `Stop-Service LConnectServiceWatcher` succeeds, `Stop-Service LConnectService` then throws,
    so the force-kill is never reached and L-Connect's window is still up. Starting it again
    would put a second window on the user's screen over the one they still have.
    """
    from podle.cli import _handoff_script

    log, home = tmp_path / "actions.txt", tmp_path / "handshake"
    home.mkdir()
    script = tmp_path / "handoff.ps1"
    script.write_text(
        fake_lconnect_world(
            log,
            services={"LConnectServiceWatcher": "Running", "LConnectService": "Running"},
            processes=[(101, "L-Connect 3"), (102, "L-Connect-Service")],
            stuck=["LConnectService"],
        )
        + _handoff_script(home / "ready", home / "error.txt", os.getpid())
    )
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script)],
        capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 1
    assert log.read_text().split() == [
        "stop-service:LConnectServiceWatcher",
        "start-service:LConnectServiceWatcher",
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="the handoff script only runs on Windows")
def test_a_kill_that_missed_is_not_a_takedown_to_put_back(tmp_path):
    """docs/setup.md: only what this run stopped comes back, and a missed kill stopped nothing.

    The user closes L-Connect's window themselves in the moment between the helper listing the
    processes and killing them, so that kill reports no such process - while the service process
    beside it really is taken down. Treating the enumeration as the takedown would end the run by
    opening a window the user had already closed.
    """
    from podle.cli import _handoff_script

    log, home = tmp_path / "actions.txt", tmp_path / "handshake"
    home.mkdir()
    script = tmp_path / "handoff.ps1"
    script.write_text(
        fake_lconnect_world(
            log,
            services={},
            processes=[(101, "L-Connect 3"), (102, "L-Connect-Service")],
            vanished=[101],
        )
        + _handoff_script(home / "ready", home / "error.txt", os.getpid())
    )
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script)],
        capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert (home / "ready").exists()
    assert log.read_text().split() == [
        "stop-process-missed:101",
        "stop-process:102",
        "start-service:LConnectService",
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="the handoff script only runs on Windows")
def test_a_force_killed_service_comes_back_even_though_it_was_not_running(tmp_path):
    """docs/setup.md: whatever this run took down comes back - a kill mid-startup included.

    `LConnectService` is still coming up when the lights start, so it is never `Stop-Service`d,
    but the force-kill takes its process down all the same. Leaving it down would end the run
    with the fan and pump curves paused, which is the outcome the restore exists to prevent.
    """
    from podle.cli import _handoff_script

    log, home = tmp_path / "actions.txt", tmp_path / "handshake"
    home.mkdir()
    script = tmp_path / "handoff.ps1"
    script.write_text(
        fake_lconnect_world(
            log,
            services={"LConnectService": "StartPending"},
            processes=[(202, "L-Connect-Service")],
        )
        + _handoff_script(home / "ready", home / "error.txt", os.getpid())
    )
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script)],
        capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert (home / "ready").exists()
    assert log.read_text().split() == ["stop-process:202", "start-service:LConnectService"]


@pytest.mark.skipif(sys.platform != "win32", reason="the handoff script only runs on Windows")
def test_handoff_starts_nothing_it_did_not_stop(tmp_path):
    """docs/setup.md: L-Connect comes back only if it was this run that stopped it.

    Both shipped blocks run for real here, which is safe precisely because no L-Connect component
    is running: the helper must find nothing to take down, and so must leave nothing started
    behind it - no service and no window - rather than opening an L-Connect the user never had.
    """
    from podle.cli import _handoff_script
    from podle.wireless.transport import running_lconnect_processes

    if running_lconnect_processes():
        pytest.skip("L-Connect is running; this case is about a PC where it is not")
    home = tmp_path / "handshake"
    home.mkdir()
    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"])
    try:
        script = tmp_path / "handoff.ps1"
        script.write_text(_handoff_script(home / "ready", home / "error.txt", parent.pid))
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(script)],
            capture_output=True, text=True, timeout=120,
        )
    finally:
        parent.wait()
    assert done.returncode == 0, done.stdout + done.stderr
    assert (home / "ready").exists() and not (home / "error.txt").exists()
    assert done.stderr == ""  # an unconditional restore errors here, naming the missing services
    assert running_lconnect_processes() == []


def test_serve_drives_the_home_pointed_at_by_podle_home(
    tmp_path, monkeypatch, capsys, lconnect_running, sender_dongle
):
    """PODLE_HOME (src/podle/config.py) picks devices.toml and profiles/ for the run that drives."""
    from podle.cli import main

    (tmp_path / "devices.toml").write_text(
        '[[device]]\nname = "Only Fan"\nmac = "aa:bb:cc:dd:ee:01"\n'
        'kind = "fans"\nrole = "front"\nled_count = 8\nsegments = 1\n'
    )
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "only-here.toml").write_text(
        'name = "Only Here"\ntheme = "sakura_frost"\nsignals = ["clock"]\n'
    )
    monkeypatch.setenv("PODLE_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")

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
    assert "sakura-frost" in output.err
    assert "Traceback" not in output.err


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_explicit_unusable_wireless_profile_is_not_substituted(
    tmp_path, monkeypatch, capsys, extra
):
    from podle.cli import main

    (tmp_path / "sakura-frost.toml").write_text(
        'theme = "sakura_frost"\n[wireless]\ntargets = ["keyboard"]\n'
    )
    (tmp_path / "working.toml").write_text('theme = "sakura_frost"\n')
    monkeypatch.setattr("podle.config.profiles_dir", lambda: tmp_path)
    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    assert main([
        "serve", "sakura-frost", "--duration", "0.01", "--port", "0", *extra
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
    assert "no profile" in capsys.readouterr().err


def test_http_switch_renders_in_install_tick_without_restart(devices, monkeypatch):
    """The POST acknowledges a live install; that very tick renders it on the same engine/buffers."""
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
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
    ctl.switch("sakura-frost")
    pump = _pump(devices)
    ctl.engine.tick(0.0)
    was = ctl.engine.frames[pump.name].copy()
    before = (profile_files / "sakura-frost.toml").read_bytes()

    ctl.set_palette("sakura-frost", {"cyan": "#FF0000"})

    ctl.engine.tick(0.1)
    now = ctl.engine.frames[pump.name]
    assert now[:, 0].min() > now[:, 1].max() and now[:, 0].min() > now[:, 2].max()
    assert not (now == was).all()
    assert ctl.state()["colors"] == {"white": "#FFF1E6", "pink": "#FF9ED8", "cyan": "#FF0000"}
    assert (profile_files / "sakura-frost.toml").read_bytes() == before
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
    ctl.switch("sakura-frost")
    with pytest.raises(ValueError, match="gold"):
        ctl.set_palette("sakura-frost", {"gold": "#FFD700"})
    preview.close()
    ctl.close()


def test_set_palette_ignores_a_request_for_a_profile_no_longer_active(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
    ctl.switch("glacier-aurora")
    ctl.set_palette("sakura-frost", {"cyan": "#FF0000"})  # a newer switch already won; no error, no effect
    assert ctl.profile.slug == "glacier-aurora"
    preview.close()
    ctl.close()


def test_save_palette_refuses_when_not_the_active_profile(devices, profile_files):
    before = (profile_files / "glacier-aurora.toml").read_bytes()
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
    with pytest.raises(ValueError, match="active profile"):
        ctl.save_palette("glacier-aurora")
    assert (profile_files / "glacier-aurora.toml").read_bytes() == before
    preview.close()
    ctl.close()


def test_save_palette_writes_only_the_palette_colours(devices, profile_files):
    frost = profile_files / "sakura-frost.toml"
    frost.write_text(frost.read_text(encoding="utf-8") + '\n[vendor]\nsecret = "keep"\n', encoding="utf-8")
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
    ctl.set_palette("sakura-frost", {"cyan": "#112233"})

    ctl.save_palette("sakura-frost")

    text = frost.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["palette"]["cyan"] == "#112233"
    assert data["palette"]["white"] == "#FFF1E6"
    assert data["vendor"]["secret"] == "keep"
    assert "# warm white" in text  # a comment on a colour we did not change survives
    preview.close()
    ctl.close()


def test_api_palette_preview_and_save(site, profile_files):
    frost = profile_files / "sakura-frost.toml"
    frost_before = frost.read_bytes()
    glacier_before = (profile_files / "glacier-aurora.toml").read_bytes()

    status, body = request(site, "POST", "/api/palette", {"slug": "sakura-frost", "colors": {"cyan": "#112233"}})
    payload = json.loads(body)
    assert status == 200
    assert payload["colors"] == {"white": "#FFF1E6", "pink": "#FF9ED8", "cyan": "#112233"}
    assert frost.read_bytes() == frost_before  # nothing saved yet

    status, body = request(site, "POST", "/api/save", {"slug": "sakura-frost"})
    payload = json.loads(body)
    assert status == 200 and payload["profile"] == "sakura-frost"
    data = tomllib.loads(frost.read_text(encoding="utf-8"))
    assert data["palette"]["cyan"] == "#112233"
    assert (profile_files / "glacier-aurora.toml").read_bytes() == glacier_before


def test_api_palette_rejects_unknown_colour(site):
    status, body = request(site, "POST", "/api/palette", {"slug": "sakura-frost", "colors": {"gold": "#FFD700"}})
    assert status == 400 and "gold" in json.loads(body)["error"]


def test_api_save_refuses_a_profile_that_is_not_active(site, profile_files):
    status, body = request(site, "POST", "/api/save", {"slug": "glacier-aurora"})
    assert status == 400 and "active profile" in json.loads(body)["error"]


def test_api_save_refuses_an_unsupported_palette_form(site, profile_files):
    frost = profile_files / "sakura-frost.toml"
    frost.write_text(
        'name = "Sakura Frost"\ntheme = "sakura_frost"\nsignals = ["clock"]\n\n'
        '[palette]\nwhite = ["#FFF1E6"]\npink = "#FF9ED8"\ncyan = "#5CE1E6"\n',
        encoding="utf-8",
    )
    before = frost.read_bytes()
    status, body = request(site, "POST", "/api/save", {"slug": "sakura-frost"})
    assert status == 400
    assert frost.read_bytes() == before


@pytest.mark.parametrize("path, body", [
    ("/api/palette", {"slug": "sakura-frost", "colors": {}}),
    ("/api/palette", {"slug": "sakura-frost"}),
    ("/api/palette", {"colors": {"cyan": "#FF0000"}}),
    ("/api/palette", {"slug": "sakura-frost", "colors": {"cyan": 5}}),
    ("/api/palette", {"slug": "sakura-frost", "colors": {"cyan": None}}),
    ("/api/palette", {"slug": "sakura-frost", "colors": {"cyan": ["#FF0000"]}}),
    ("/api/palette", {"slug": "sakura-frost", "colors": {"cyan": "not a colour"}}),
    ("/api/save", {}),
])
def test_api_palette_and_save_reject_bad_input(site, path, body):
    status, _ = request(site, "POST", path, body)
    assert status == 400
