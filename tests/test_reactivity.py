"""Off, music and voice on every profile, and what of it reaches loops the devices play by themselves."""

import gc
import json
import re
import threading
import time
import tracemalloc

import numpy as np
import pytest

from conftest import PUMP_AND_STRIMERS, stub_encode
from test_serve import make_controller, request
from test_wireless_output import Clock, fake_registry

from podle import reactivity
from podle.config import list_profiles, load_profile
from podle.loop import LoopBuffer, fit_to_loop
from podle.outputs import wireless
from podle.outputs.wireless import MIN_GAP_S, WirelessOutput
from podle.reactions import compose, make_reaction
from podle import serve
from podle.serve import SiteServer
from podle.signals.voice import VoiceFeed
from podle.themes import build_params, load_theme
from podle.wireless.transport import DryRunTransport

LOUD = {"level": 1.0, "bass": 0.9, "mid": 0.8, "treble": 0.7, "beat": 1.0, "voice": 1.0, "voice.speaking": 1.0}
SONG = {"bpm": 120.0, "bpm_conf": 0.9, "silent": 0.0, "level": 0.8, "bass": 0.8, "mid": 0.5, "treble": 0.5}


def frame(slug, devices, signals, mode, t=3.0):
    p = load_profile(slug)
    theme = load_theme(p.theme)
    params = build_params(theme, devices, p.palette, p.params)
    out = {d.name: np.zeros((d.led_count, 3), np.uint8) for d in devices}
    reactivity.plan(p, theme, mode).render(devices)(t, signals, params, out)
    return out


def light(frames):
    return float(np.mean([f.mean() for f in frames.values()]))


def output(slug, devices, mode, signals, **kw):
    """A dry wireless output for one profile in one mode, on a fake clock, recording its loops."""
    p = load_profile(slug)
    theme = load_theme(p.theme)
    react = reactivity.plan(p, theme, mode)
    clock, loops = Clock(), {}
    out = WirelessOutput(
        devices, theme, react.render(devices, loop=True), build_params(theme, devices, p.palette, p.params),
        rf_devices=fake_registry(devices), transport_factory=DryRunTransport, clock=clock, watch=react.watch,
        beats=int(react.wireless.get("beats", 8)), frames_per_beat=int(react.wireless.get("frames_per_beat", 6)), **kw,
    )
    stub_encode(out, loops)
    out._upload_device = lambda *a: None
    out.bind_signals(signals)
    return out, clock, loops


def uploads(out, clock, seconds, change=lambda t: None, step=1 / 30):
    """Run the output on the fake clock, taking each queued loop at once. Returns when they were queued."""
    times, start = [], clock.t
    while clock.t - start < seconds:
        clock.t += step
        change(clock.t - start)
        out.send({})
        if out._jobs.pop("loop", None):
            times.append(round(clock.t - start, 2))
    return times


# --- modes ---------------------------------------------------------------------

@pytest.mark.parametrize("slug", list_profiles())
def test_every_profile_ignores_sound_when_off_and_shows_it_when_on(slug, devices):
    quiet = {"silent": 1.0}
    off = frame(slug, devices, quiet, "off")
    assert light(off) > 1
    assert all((off[n] == f).all() for n, f in frame(slug, devices, LOUD, "off").items())
    for mode in ("music", "voice"):
        still, moved = frame(slug, devices, quiet, mode), frame(slug, devices, LOUD, mode)
        assert light(moved) > 1.25 * light(still), mode
        assert light(still) > 0.1 * light(off), f"{mode}: a quiet room must not go dark"


def test_pink_nebula_off_is_exactly_the_theme(devices):
    """The owner's favourite: live and on the devices, the bare theme and nothing else."""
    p = load_profile("pink-nebula")
    assert p.react == "off"
    theme = load_theme(p.theme)
    params = build_params(theme, devices, p.palette, p.params)
    bare = {d.name: np.zeros((d.led_count, 3), np.uint8) for d in devices}
    theme.render(3.0, {}, params, bare)
    assert all((bare[n] == f).all() for n, f in frame("pink-nebula", devices, LOUD, "off").items())

    out, clock, _ = output("pink-nebula", devices, "off", dict(SONG, bpm=0.0))
    buf = LoopBuffer(devices, 280, 0.1)
    before = buf.render(theme, fit_to_loop(theme, params, buf.period), {})
    for clock.t in (0.0, 7.3):
        _, now, _ = out._render_loop_for(theme, params, out.buf, out._looper.render, 40, ("free",), {})
        for name, loop in now.items():  # started later, it is the same loop from a later frame
            assert (loop == np.roll(before[name], -round(clock.t / 0.1), axis=0)).all()


def test_pink_nebula_keeps_its_hue_while_reacting(devices):
    off = frame("pink-nebula", devices, {}, "off")
    for mode in ("music", "voice"):
        for name, f in frame("pink-nebula", devices, LOUD, mode).items():
            assert f.max() < 255, "bright enough to clip is bright enough to wash out"
            a, b = off[name].sum(0) / off[name].sum(), f.sum(0) / f.sum()
            assert np.abs(a - b).max() < 0.02


def test_plan_signals_and_watches(devices):
    def of(slug, mode=None):
        p = load_profile(slug)
        r = reactivity.plan(p, load_theme(p.theme), mode)
        return r.mode, r.signals, r.watch

    assert of("pink-nebula") == ("off", ("clock",), ())
    assert of("pink-nebula", "music") == ("music", ("clock", "audio"), ("level",))
    assert of("cyberpunk") == ("music", ("clock", "audio"), ("level",))
    assert of("cyberpunk", "voice") == ("voice", ("clock", "voice"), ("voice.speaking",))
    assert of("cyberpunk", "off") == ("off", ("clock",), ())
    assert of("voice-calm") == ("voice", ("clock", "voice"), ("voice.speaking",))
    with pytest.raises(ValueError, match="unknown reactivity"):
        of("cyberpunk", "loud")


# --- one Sakura ------------------------------------------------------------------

def test_there_is_only_one_sakura():
    assert [s for s in list_profiles() if "sakura" in s] == ["sakura"]
    for old in ("sakura-frost", "sakura-music", "sakura-hydroshift"):
        with pytest.raises(FileNotFoundError):
            load_profile(old)
    p = load_profile("sakura")
    assert not p.lcd and "targets" not in p.wireless


def test_the_one_sakura_looks_like_the_old_two(devices):
    """Off is Sakura Frost. Music is Sakura Music, rebuilt here from the settings that file had."""
    theme = load_theme("sakura_frost")
    old = {"fan_speed": 0.05, "pulse_speed": 0.12, "pump_brightness": 0.5}

    def was(params, reactions, signals):
        out = {d.name: np.zeros((d.led_count, 3), np.uint8) for d in devices}
        params = build_params(theme, devices, None, {**old, **params})
        compose(theme.render, [make_reaction(r, devices) for r in reactions])(3.0, signals, params, out)
        return out

    frost = was({"fan_brightness": 0.6, "strimer_brightness": 0.45}, [], {})
    assert all((frost[n] == f).all() for n, f in frame("sakura", devices, LOUD, "off").items())
    music = [
        {"type": "intensity", "source": "level", "targets": ["fans"], "floor": 0.35, "curve": 1.2, "smooth": 0.08},
        {"type": "pulse", "source": "beat", "targets": ["strimer"], "color": "#FF9ED8", "amount": 0.6, "sharpness": 2.0},
    ]
    for signals in ({}, {"level": 0.5, "beat": 0.5}, LOUD):
        before = was({"fan_brightness": 0.7, "strimer_brightness": 0.5}, music, signals)
        for name, f in frame("sakura", devices, signals, "music").items():
            assert np.abs(f.astype(int) - before[name]).max() <= 3, name


# --- control ---------------------------------------------------------------------

def test_the_choice_stays_across_profiles_and_keeps_unsaved_colours(devices):
    ctl, _ = make_controller(devices)
    try:
        ctl.switch("sakura")
        ctl.set_palette("sakura", {"cyan": "#112233"})
        ctl.set_react("voice")
        assert ctl.state()["colors"]["cyan"] == "#112233"
        assert [s.name for s in ctl.engine.signals] == ["clock", "voice"]
        ctl.switch("pink-nebula")
        assert ctl.react.mode == "voice"
        ctl.set_react("off")
        assert [s.name for s in ctl.engine.signals] == ["clock"]
        assert ctl.engine.signal_values["level"] == 0.0
        with pytest.raises(ValueError):
            ctl.set_react("loud")
    finally:
        ctl.close()


def test_a_mode_and_a_profile_queued_together_both_apply(devices):
    for order in (("profile", "react"), ("react", "profile")):
        ctl, _ = make_controller(devices)
        try:
            ctl.switch("sakura")
            calls = {"profile": (ctl.switch, "pink-nebula"), "react": (ctl.set_react, "voice")}
            threads = []
            with ctl._lock:
                for kind in order:
                    before = ctl._requests[kind]
                    threads.append(threading.Thread(target=calls[kind][0], args=(calls[kind][1],)))
                    threads[-1].start()
                    while ctl._requests[kind] == before:
                        time.sleep(0.001)
            for th in threads:
                th.join(5)
            assert (ctl.profile.slug, ctl.react.mode) == ("pink-nebula", "voice"), order
        finally:
            ctl.close()


@pytest.mark.parametrize("block, mode, source, needs", [
    ("reaction", "music", "voice.speaking", "voice"),
    ("voice", "voice", "level", "audio"),
])
def test_a_source_the_mode_does_not_run_is_refused(devices, tmp_path, block, mode, source, needs):
    path = tmp_path / "dead.toml"
    path.write_text(f'theme = "sakura_frost"\nreact = "{mode}"\n[[{block}]]\ntype = "intensity"\nsource = "{source}"\n')
    p = load_profile(path)
    with pytest.raises(ValueError, match=f"needs the {needs} signal"):
        reactivity.plan(p, load_theme(p.theme)).render(devices)


def test_a_reaction_without_a_type_says_so(devices, tmp_path):
    path = tmp_path / "untyped.toml"
    path.write_text('theme = "sakura_frost"\n[[reaction]]\nsource = "level"\n')
    p = load_profile(path)
    with pytest.raises(ValueError, match="unknown reaction type None"):
        reactivity.plan(p, load_theme(p.theme)).render(devices)


@pytest.mark.parametrize("mode", ["music", "voice"])
def test_only_this_pc_is_told_what_is_being_heard(devices, monkeypatch, mode):
    ctl, preview = make_controller(devices)
    ctl.switch("pink-nebula")
    ctl.set_react(mode)
    signal = next(s for s in ctl.engine.signals if s.name != "clock")
    signal.status = lambda: {"state": "private"}
    preview.open()
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        assert b"private" in request(srv, "GET", "/api/state")[1]
        monkeypatch.setattr(serve._SiteHandler, "_is_local", lambda self: False)
        for method, path, body in (("GET", "/api/state", None), ("POST", "/api/react", {"mode": mode}),
                                   ("POST", "/api/power", {"on": True})):
            status, answer = request(srv, method, path, body)
            assert status == 200 and b"private" not in answer
            assert set(json.loads(answer)["react"]) == {"mode", "modes", "delay"}
    finally:
        srv.close()
        preview.close()
        ctl.close()


def test_a_switch_renders_from_the_beat_as_it_is_after_waiting(devices, monkeypatch):
    ctl, _ = make_controller(devices)
    ctl.switch("cyberpunk")
    out, _, _ = output("cyberpunk", devices, "music", {})
    ctl.attach_wireless(out)
    out.settle_s = 0.0
    out.open()
    seen = []
    render = out.render_retarget

    def waited(plan):
        ctl.engine.signal_values["beat_phase"] = 0.75

    monkeypatch.setattr(out, "wait_for_retarget_upload", waited)
    monkeypatch.setattr(out, "render_retarget",
                        lambda plan, signals: seen.append(signals["beat_phase"]) or render(plan, signals))
    try:
        ctl.engine.signal_values["beat_phase"] = 0.25
        ctl.switch("audio-pulse")
        assert seen == [0.75]
    finally:
        out.close()
        ctl.close()


def test_a_change_drops_a_loop_still_compressing_and_resuming_sends_it_again(devices, monkeypatch):
    out, clock, _ = output("pink-nebula", devices, "off", {})
    del out._encode_loops
    compressing, release = threading.Event(), threading.Event()

    def slow(loop):
        compressing.set()
        release.wait(10)
        return b"", 6

    monkeypatch.setattr(wireless, "fit_loop", slow)
    sent = []
    out._upload_device = lambda device, rf, eff: sent.append(device.name)
    out.open()
    try:
        out.send({})
        assert compressing.wait(5)
        started = time.perf_counter()
        out.pause_for_retarget()
        assert time.perf_counter() - started < 2.0
        assert not sent and not out.stats.errors
        out.resume()
        release.set()
        clock.t += 10.0
        out.send({})
        deadline = time.time() + 5
        while len(sent) < len(devices) and time.time() < deadline:
            time.sleep(0.01)
        assert set(sent) == {d.name for d in devices}
    finally:
        release.set()
        out.close()


def test_api_react(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("pink-nebula")
    preview.open()
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        state = json.loads(request(srv, "GET", "/api/state")[1])["react"]
        assert state["mode"] == "off" and state["modes"] == ["off", "music", "voice"] and state["delay"] == ""
        status, body = request(srv, "POST", "/api/react", {"mode": "music"})
        react = json.loads(body)["react"]
        assert status == 200 and react["mode"] == "music" and "seconds" in react["delay"]
        for bad in ({"mode": "loud"}, {}, {"mode": ["music"]}):
            assert request(srv, "POST", "/api/react", bad)[0] == 400
        assert json.loads(request(srv, "GET", "/api/state")[1])["react"]["mode"] == "music"
    finally:
        srv.close()
        preview.close()
        ctl.close()


# --- on the devices ----------------------------------------------------------------

def test_louder_music_is_a_brighter_loop_with_the_beat_in_it(devices):
    """What used to be impossible: the level at upload time was frozen or replaced by a made-up one."""
    out, clock, _ = output("pink-nebula", devices, "music", dict(SONG))
    key = ("bpm", 120)

    def loop(level):
        return out._render_loop_for(out.theme, out.params, out.buf, out._looper.render, 24, key,
                                    {**SONG, "level": level})[1]["bottom fans"].reshape(144, -1).mean(axis=1)

    quiet, loud = loop(0.2), loop(1.0)
    assert loud.mean() > 1.3 * quiet.mean()
    beats = loud.reshape(24, 6).mean(axis=0)
    assert beats.argmax() == 0 and beats[0] > 1.15 * beats[-1]


def test_a_loudness_change_uploads_once_and_steady_music_only_resyncs(devices):
    sig = dict(SONG)
    out, clock, _ = output("cyberpunk", devices, "music", sig, refresh_s=1000.0)
    assert uploads(out, clock, 30) == [pytest.approx(0.03, abs=0.01)]

    def drop(t):
        sig["level"] = 0.2

    times = uploads(out, clock, 30, drop)
    assert 1 <= len(times) <= 3 and times[0] < 2.0


def test_wild_sound_never_floods_the_dongle(devices):
    sig = dict(SONG)
    out, clock, _ = output("cyberpunk", devices, "music", sig)

    def wild(t):
        sig["level"] = 1.0 if int(t / 1.7) % 2 else 0.0
        sig["bpm"] = 80.0 + 60.0 * (int(t / 1.3) % 2)
        sig["silent"] = float(int(t / 5) % 2)

    times = uploads(out, clock, 60, wild)
    assert len(times) > 5 and min(np.diff(times)) >= MIN_GAP_S - 0.05
    out.stats.last_send_ms = 3000.0  # a slow dongle gets at least as much rest as work
    times = uploads(out, clock, 60, wild)
    assert min(np.diff(times)) >= 6.0 - 0.05


def test_she_speaks_and_stops(devices):
    sig = {"voice": 0.0, "voice.speaking": 0.0}
    out, clock, _ = output("pink-nebula", devices, "voice", sig)
    assert len(uploads(out, clock, 20)) == 1  # idle: uploaded once, then left alone

    def speak(t):
        sig["voice.speaking"] = float(t < 10)
        sig["voice"] = 0.5 + 0.5 * np.sin(9 * t) if t < 10 else 0.0

    times = uploads(out, clock, 20, speak)
    assert times == [pytest.approx(0.03, abs=0.05), pytest.approx(10.0, abs=0.1)]


def test_a_voice_blocks_own_source_reaches_the_devices(devices, tmp_path):
    path = tmp_path / "front.toml"
    path.write_text(
        'theme = "sakura_frost"\nsignals = ["clock", "focus"]\nreact = "voice"\n'
        '[[voice]]\ntype = "intensity"\nsource = "focus.discord"\nfloor = 0.2\n'
        '[[voice]]\ntype = "intensity"\nsource = "voice"\nfloor = 1.0\n'
    )
    sig = {"focus.discord": 0.0, "voice": 0.0, "voice.speaking": 0.0}
    out, clock, loops = output(str(path), devices, "voice", sig)
    sent, queue = [], out._queue

    def keep(job):
        sent.append(job[1][1]["HS II S1"].mean())
        queue(job)

    out._queue = keep
    uploads(out, clock, 5)
    uploads(out, clock, 5, lambda t: sig.update(voice=float(int(t) % 2)))
    assert len(sent) == 1
    uploads(out, clock, 5, lambda t: sig.update({"focus.discord": 1.0}))
    assert len(sent) == 2 and sent[1] > 3 * sent[0]


def test_an_onset_reaction_flashes_on_the_beat_of_the_uploaded_loop(devices, tmp_path):
    path = tmp_path / "onset.toml"
    path.write_text(
        'theme = "sakura_frost"\nreact = "music"\n'
        '[[reaction]]\ntype = "pulse"\nsource = "onset"\ncolor = "#00FF00"\namount = 1.0\nsharpness = 1.0\n'
    )
    out, _, loops = output(str(path), devices, "music", dict(SONG), settle_s=0.0)
    out.open()
    try:
        out.upload_current()
    finally:
        out.close()
    pump = loops["HS II S1"].astype(float)
    green = (pump[..., 1] / pump.sum(axis=2)).mean(axis=1).reshape(8, 6)
    assert (green[:, 0] > green[:, 5] + 0.2).all()


@pytest.mark.parametrize("short_delay", [1.4, 0.6])
def test_the_beat_stays_on_time_when_the_loop_changes_length(devices, short_delay):
    """A device starts a loop `delay` after it was rendered on a beat, so beats 0.5 s apart fall where
    that leaves them. Compressing is what takes the time, and a shorter loop takes less of it."""
    sig = {**SONG, "beat_phase": 0.0}
    out, clock, loops = output("audio-pulse", devices, "music", sig)
    record = out._encode_loops
    delays = {280: 2.8, 140: short_delay}

    def encode(targets, interval_s, rendered, between=None):
        clock.t += delays[len(rendered["HS II S1"])]
        return record(targets, interval_s, rendered, between)

    out._encode_loops = encode

    def upload(beats):
        plan = out.prepare_retarget(out.theme, out._looper.render, out.params, beats=beats, frames_per_beat=7)
        out.upload_retarget(plan, out.render_retarget(plan, sig))
        out.apply_retarget(plan)
        return int(loops["HS II S1"][:7].reshape(7, -1).sum(axis=1).argmax())

    def due(delay):
        return round((-delay % 0.5) / 0.5 * 7) % 7

    out.open()
    try:
        upload(40)
        first = upload(20)
        if short_delay == 1.4:
            assert first == due(1.4)
        assert upload(20) == due(short_delay)
    finally:
        out.close()


def test_the_flash_is_as_strong_wherever_the_beat_falls_between_frames(devices, tmp_path):
    path = tmp_path / "flash.toml"
    path.write_text(
        'theme = "sakura_frost"\nreact = "music"\n[[reaction]]\ntype = "pulse"\nsource = "beat"\n'
        'targets = ["pump"]\ncolor = "#00FF00"\namount = 1.0\nsharpness = 2.0\n'
    )
    sig = dict(SONG)
    out, _, loops = output(str(path), devices, "music", sig, settle_s=0.0)
    bluest = []
    out.open()
    try:
        for sig["beat_phase"] in (0.0, 0.08, 0.1, 0.16, 0.42, 0.9):
            out.upload_current()
            bluest.append(int(loops["HS II S1"][..., 2].min()))  # the flash takes the cyan ring's blue away
    finally:
        out.close()
    assert bluest[0] < 40 and set(bluest) == {bluest[0]}


def test_the_beat_lands_where_the_song_has_it(devices):
    out, clock, _ = output("audio-pulse", devices, "music", dict(SONG))
    clock.t = 0.0
    for clock.t, phase in ((0.0, 0.0), (0.7, 0.25), (3.21, 0.5), (9.9, 0.9)):
        _, loops, _ = out._render_loop_for(out.theme, out.params, out.buf, out._looper.render, 8, ("bpm", 120),
                                           {**SONG, "beat_phase": phase})
        lit = loops["HS II S1"].reshape(48, -1).sum(axis=1).astype(float)
        first = lit[:6].argmax()  # frames until the next beat, six to a beat
        assert first == pytest.approx((1.0 - phase) % 1.0 * 6, abs=1.0), phase


def test_a_failed_upload_is_tried_again(devices):
    out, clock, _ = output("pink-nebula", devices, "off", {})
    assert len(uploads(out, clock, 10)) == 1
    out._failed = True
    assert uploads(out, clock, 1) != []


def test_a_waiting_lcd_block_goes_out_between_two_devices(devices):
    """That block carries the pump speed, so it must not wait for a whole pass."""
    out, _, _ = output(PUMP_AND_STRIMERS, devices, "music", {}, lcd=load_profile(PUMP_AND_STRIMERS).lcd)
    order = []
    out._write_lcd = lambda *a: order.append("lcd")

    def upload(device, rf, eff):
        order.append(device.name)
        if len(order) == 2:
            out._jobs["lcd"] = ("lcd", None)

    out._upload_device = upload
    out._upload(0.1, {d.name: np.zeros((1, d.led_count, 3), np.uint8) for d in out.devices})
    assert order[:4] == [devices[0].name, devices[1].name, "lcd", devices[2].name]


def test_a_waiting_lcd_block_goes_out_while_a_loop_is_compressed(devices, monkeypatch):
    import threading

    out, _, _ = output(PUMP_AND_STRIMERS, devices, "music", {}, lcd=load_profile(PUMP_AND_STRIMERS).lcd)
    del out._encode_loops  # the real one, with a codec that is still busy when the block comes due
    written = threading.Event()
    out._write_lcd = lambda *a: written.set()
    monkeypatch.setattr(wireless, "fit_loop", lambda loop: (b"", 6 if written.wait(5) else 0))
    out._jobs["lcd"] = ("lcd", None)
    out._upload(0.1, {d.name: np.zeros((1, d.led_count, 3), np.uint8) for d in out.devices})
    assert set(out.stats.colour_bits.values()) == {6}


def test_reacting_loops_are_short_enough_to_compress_in_time(devices):
    """Measured on the PC: 280 frames took 6.4 s to compress, 144 under a second. Off can take its time."""
    for slug in list_profiles():
        for mode in ("music", "voice"):
            p = load_profile(slug)
            w = reactivity.plan(p, load_theme(p.theme), mode).wireless
            assert int(w.get("beats", 8)) * int(w.get("frames_per_beat", 6)) <= 150, (slug, mode)


def test_following_the_sound_does_not_allocate(devices):
    sig = dict(SONG)
    out, clock, _ = output("cyberpunk", devices, "music", sig, refresh_s=1e9)
    uploads(out, clock, 5)
    gc.collect()
    flt = [tracemalloc.Filter(False, tracemalloc.__file__)]
    tracemalloc.start()
    try:
        for _ in range(200):
            clock.t += 0.03
            out.send({})
        before = tracemalloc.take_snapshot()
        for _ in range(5000):
            clock.t += 0.03
            out.send({})
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    stats = after.filter_traces(flt).compare_to(before.filter_traces(flt), "lineno")
    assert sum(s.size_diff for s in stats) < 2048, "\n".join(map(str, stats[:4]))


PASS_S = 0.9 + 0.8  # compressing Pink Nebula's loop, then sending it: both measured on the PC


def promised(mode):
    """The most seconds each "a to b" in the delay text the site shows allows."""
    return [int(n) for n in re.findall(r"\d+ to (\d+)", reactivity.DELAY[mode])]


def test_louder_or_quieter_reaches_the_lights_within_the_promise(devices):
    sig = dict(SONG)
    out, clock, _ = output("pink-nebula", devices, "music", sig, refresh_s=1000.0)
    assert len(uploads(out, clock, 0.1)) == 1  # the worst moment to change: an upload has just gone

    def quieter(t):
        sig["level"] = 0.5

    most, = promised("music")
    assert uploads(out, clock, 10, quieter)[0] + PASS_S <= most


def test_her_starting_and_stopping_reach_the_lights_within_the_promise(devices):
    feed = VoiceFeed(clock=lambda: clock.t)
    out, clock, _ = output("pink-nebula", devices, "voice", feed.values)
    assert len(uploads(out, clock, 0.1)) == 1
    starts, stops = promised("voice")

    def talking(t):
        feed.feed({"type": "voice_level", "level": 0.5})
        feed.tick()

    started = uploads(out, clock, 2.1, talking)
    assert len(started) == 1 and started[0] + PASS_S <= starts
    stopped = uploads(out, clock, 10, lambda t: feed.tick())
    assert len(stopped) == 1 and stopped[0] + PASS_S <= stops
