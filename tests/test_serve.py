"""`illuminate serve`: masters, live profile swaps, the HTTP API. Nothing touches USB or real audio."""

import gc
import http.client
import json
import threading
import time
import tracemalloc

import numpy as np
import pytest

from podle.config import list_profiles
from podle.control import Controller, Masters
from podle.outputs.preview import PreviewOutput
from podle.outputs.wireless import WirelessOutput
from podle.serve import SiteServer
from podle.signals import make_signal
from podle.signals.fake_audio import FakeAudio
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


def test_wireless_follows_switches_and_masters(devices):
    ctl, _ = make_controller(devices)
    ctl.switch("sakura-frost")
    w = WirelessOutput(devices, ctl.theme, ctl.loop_render, ctl.wireless_params(),
                       rf_devices=fake_registry(devices), transport_factory=DryRunTransport)
    ctl.attach_wireless(w)
    w._tempo_key = ("free",)
    ctl.set_masters(speed=2.0)
    assert w._tempo_key is None  # forces a fresh upload
    assert w.params["fan_speed"] == pytest.approx(ctl.params["fan_speed"] * 2.0)
    ctl.switch("glacier-aurora")
    assert w.theme.__name__.endswith("glacier_aurora")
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
    assert all(c.startswith("#") for p in profiles for c in p["palette"])


def test_api_switch_and_masters(site):
    status, body = request(site, "POST", "/api/profile", {"slug": "glacier-aurora"})
    assert status == 200 and json.loads(body)["profile"] == "glacier-aurora"
    status, body = request(site, "POST", "/api/masters", {"brightness": 0.4, "groups": {"pump": 0.5}})
    m = json.loads(body)["masters"]
    assert status == 200 and m["brightness"] == 0.4 and m["groups"]["pump"] == 0.5


@pytest.mark.parametrize("path, body", [
    ("/api/profile", {"slug": "no-such-profile"}),
    ("/api/profile", {}),
    ("/api/masters", {"groups": {"keyboard": 1}}),
    ("/api/masters", {"groups": [1]}),
])
def test_api_rejects_bad_input(site, path, body):
    status, _ = request(site, "POST", path, body)
    assert status == 400


@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.example"},
    {"Host": "evil.example:8765"},
])
def test_api_rejects_other_sites(site, headers):
    status, _ = request(site, "POST", "/api/masters", {"brightness": 0}, headers)
    assert status == 403
    assert site.controller.masters.brightness == 1.0
