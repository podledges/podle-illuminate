"""The TL fan screens: frame bytes, DES, cards, sensors, workers and the CLI, all on fakes.

Nothing here opens a USB device. `tests/fixtures/screens/cyan-400.frame.gz` is a reference PushJpg
transfer built independently (pycryptodome DES-CBC over the header layout of `slv3.WinUsb`) around
`cyan-400.jpg`, with the clock field set to 0x1234ABCD.
"""

import gzip
import io
import threading
import time
import tracemalloc
from pathlib import Path

import pytest

from podle.config import Screen, load_screens
from podle.outputs.tl_lcd import (
    DryRunScreenTransport,
    ScreenManager,
    ScreenStatus,
    ScreenWorker,
)
from podle.screens import des, frame
from podle.screens.sensors import Sensors

PIL = pytest.importorskip("PIL")
from podle.screens.render import Card  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "screens"
JPEG = (FIXTURES / "cyan-400.jpg").read_bytes()
CLOCK = 0x1234ABCD
# How long a test waits for a screen worker to finish its queued frame. A worker that is working
# finishes long before this, so it only bounds a hang; it is generous because a slow or busy CI
# runner (or tracemalloc) can make one real card take several seconds.
IDLE_S = 60.0
SCREENS = [Screen("69F1BC42741E1666", "side 1"), Screen("B4835AD3CB160DA6", "side 2"), Screen("E6920940141F0866", "rear LCD")]


# --- DES and the frame bytes ------------------------------------------------------------------

def test_des_matches_the_fips_46_reference_vector():
    keys = des._subkeys(bytes.fromhex("133457799BBCDFF1"))
    assert des.encrypt_block(0x0123456789ABCDEF, keys) == 0x85E813540F0AB405


@pytest.mark.parametrize("n", [0, 1, 7, 8, 9, 504])
def test_des_cbc_pads_and_round_trips(n):
    c = des.DesCbc(b"slv3tuzx", b"slv3tuzx")
    data = bytes(i % 256 for i in range(n))
    enc = c.encrypt(data)
    assert len(enc) == n + 8 - n % 8
    plain = c.decrypt_prefix(enc, len(enc) // 8)
    assert plain[:n] == data and plain[n:] == bytes([len(enc) - n]) * (len(enc) - n)


def test_a_frame_matches_the_reference_bytes_exactly():
    expected = gzip.decompress((FIXTURES / "cyan-400.frame.gz").read_bytes())
    built = frame.FrameBuilder().build(JPEG, CLOCK)
    assert len(built) == frame.TRANSFER_LEN == 102400
    assert bytes(built) == expected


def test_the_header_says_push_jpg_with_magic_clock_and_length():
    built = frame.FrameBuilder().build(JPEG, CLOCK + (7 << 32))  # only the low 32 bits of the clock
    header = des.DesCbc(frame.KEY, frame.KEY).decrypt_prefix(built, 64)
    assert header[0] == 101 and header[1] == 0
    assert header[2:4] == b"\x1a\x6d"
    assert header[4:8] == CLOCK.to_bytes(4, "little")
    assert header[8:12] == len(JPEG).to_bytes(4, "big")
    assert header[12:64] == bytes(52)
    assert bytes(built[512:512 + len(JPEG)]) == JPEG
    assert bytes(built[512 + len(JPEG):]) == bytes(frame.TRANSFER_LEN - 512 - len(JPEG))


def test_a_smaller_frame_clears_what_a_larger_one_left_in_the_reused_buffer():
    b = frame.FrameBuilder()
    big = JPEG + bytes(5000)
    b.build(big, 1)
    view = b.build(JPEG, 1)
    assert bytes(view[512 + len(JPEG):]) == bytes(frame.TRANSFER_LEN - 512 - len(JPEG))
    assert view.obj is b.buffer  # one buffer for every frame


@pytest.mark.parametrize("jpeg, message", [
    (b"", "empty"),
    (b"\xff\xd8\xff" + bytes(frame.MAX_JPEG), "at most 101888"),
    (b"\x89PNG\r\n\x1a\n" + bytes(100), "not a JPEG"),
])
def test_the_builder_refuses_what_is_not_a_frame(jpeg, message):
    with pytest.raises(ValueError, match=message):
        frame.FrameBuilder().build(jpeg, 0)


def test_the_largest_allowed_jpeg_fits_exactly():
    jpeg = b"\xff\xd8\xff" + bytes(frame.MAX_JPEG - 3)
    assert len(frame.FrameBuilder().build(jpeg, 0)) == frame.TRANSFER_LEN


@pytest.mark.parametrize("bad", [bytes(512), bytes(frame.TRANSFER_LEN), bytes(frame.TRANSFER_LEN + 1)])
def test_the_transport_check_refuses_anything_but_a_push_jpg_frame(bad):
    with pytest.raises((ValueError, PermissionError)):
        frame.check_frame(bad)


def _forged(command=101, magic=b"\x1a\x6d", length=len(JPEG), tail=0):
    header = bytearray(frame.HEADER_LEN)
    header[0] = command
    header[2:4] = magic
    header[8:12] = length.to_bytes(4, "big")
    header[frame.HEADER_LEN - 1] = tail
    out = bytearray(frame.TRANSFER_LEN)
    out[:512] = des.DesCbc(frame.KEY, frame.KEY).encrypt(bytes(header))
    out[512:512 + len(JPEG)] = JPEG
    return out


def test_the_transport_check_accepts_a_header_made_independently_of_the_builder():
    frame.check_frame(_forged())


@pytest.mark.parametrize("bad", [
    {"command": 1},
    {"command": 0x66},
    {"magic": b"\x00\x00"},
    {"length": len(JPEG) - 1},
    {"length": 0},
    {"length": frame.MAX_JPEG + 1},
    {"tail": 7},
])
def test_the_transport_check_refuses_another_command_or_a_header_that_lies_about_the_jpeg(bad):
    with pytest.raises(PermissionError):
        frame.check_frame(_forged(**bad))


def test_the_transport_check_refuses_bytes_after_the_jpeg():
    f = _forged()
    f[-1] = 1
    with pytest.raises(PermissionError):
        frame.check_frame(f)


def test_the_dry_run_transport_records_frames_and_refuses_others():
    t = DryRunScreenTransport("69F1BC42741E1666")
    with pytest.raises(RuntimeError):
        t.write(bytes(10))
    t.open()
    t.write(frame.FrameBuilder().build(JPEG, 0))
    assert t.count == 1
    with pytest.raises(PermissionError):
        t.write(bytes(frame.TRANSFER_LEN))


def test_building_frames_does_not_grow_memory():
    b = frame.FrameBuilder()
    for _ in range(3):
        b.build(JPEG, 0)
    tracemalloc.start()
    try:
        snap = tracemalloc.take_snapshot()
        for i in range(50):
            b.build(JPEG, i)
        grown = sum(s.size_diff for s in tracemalloc.take_snapshot().compare_to(snap, "filename") if s.size_diff > 0)
    finally:
        tracemalloc.stop()
    assert grown < 64 * 1024, f"frame building grew memory by {grown} bytes"


# --- cards ------------------------------------------------------------------------------------

def _image(jpeg: bytes):
    from PIL import Image

    return Image.open(io.BytesIO(jpeg))


def test_cards_are_400_square_jpegs_under_the_limit_and_stay_inside_the_round_screen():
    c = Card()
    for jpeg in (c.identify("side 1", "69F1BC42741E1666", 1),
                 c.stats({"cpu_temp": 54.2, "cpu_load": 12.0, "gpu_temp": 61.0, "gpu_load": 99.0})):
        im = _image(jpeg)
        assert im.format == "JPEG" and im.size == (400, 400) and len(jpeg) <= frame.MAX_JPEG
        gray = im.convert("L").load()
        outside = sum(1 for y in range(400) for x in range(400)
                      if gray[x, y] > 60 and (x - 200) ** 2 + (y - 200) ** 2 > 200 ** 2)
        assert outside == 0


def test_identify_cards_differ_per_screen():
    c = Card()
    a = c.identify("side 1", "69F1BC42741E1666", 1)
    b = c.identify("side 2", "B4835AD3CB160DA6", 2)
    assert a != b


def test_missing_and_impossible_readings_show_as_unavailable(monkeypatch):
    drawn = []
    c = Card()
    real = c.draw.text
    monkeypatch.setattr(c.draw, "text", lambda xy, text, **kw: (drawn.append(text), real(xy, text, **kw)))
    c.stats({"cpu_temp": None, "cpu_load": float("nan"), "gpu_temp": 400.0, "gpu_load": 37.4})
    assert drawn.count("n/a") == 3
    assert "37%" in drawn and "0°C" not in drawn


# --- sensors ----------------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class FakeGpu:
    def __init__(self, temp=61.0, load=40.0):
        self.temp, self.load, self.closed = temp, load, False

    def read(self):
        if isinstance(self.temp, Exception):
            raise self.temp
        return self.temp, self.load

    def close(self):
        self.closed = True


def test_sensors_report_fresh_values_and_drop_stale_ones():
    clock, gpu = FakeClock(), FakeGpu()
    s = Sensors(gpu=lambda: gpu, cpu_load=lambda: (lambda: 12.5), clock=clock)
    s.start()
    s.stop()  # drive polls by hand
    s._gpu = gpu
    s._cpu_load = lambda: 12.5
    s.poll()
    assert s.read() == {"cpu_temp": None, "cpu_load": 12.5, "gpu_temp": 61.0, "gpu_load": 40.0}
    gpu.temp = RuntimeError("driver reset")
    clock.t += 2.0
    s.poll()
    assert s.read()["gpu_temp"] == 61.0  # still within the freshness window
    clock.t += 2.0
    s.poll()
    assert s.read()["gpu_temp"] is None and s.read()["gpu_load"] is None
    assert s.read()["cpu_load"] == 12.5  # its reader still answers


def test_sensors_reject_impossible_values():
    clock, gpu = FakeClock(), FakeGpu(temp=-5.0, load=180.0)
    s = Sensors(gpu=None, cpu_load=None, clock=clock)
    s._gpu = gpu
    s.poll()
    assert s.read()["gpu_temp"] is None and s.read()["gpu_load"] is None


def test_a_missing_gpu_or_psutil_is_a_note_not_a_failure():
    def no_nvml():
        raise OSError("NVML not available")

    s = Sensors(gpu=no_nvml, cpu_load=lambda: None)
    s.start()
    try:
        assert s.read() == dict.fromkeys(("cpu_temp", "cpu_load", "gpu_temp", "gpu_load"))
        assert "GPU readings unavailable: NVML not available" in s.notes
        assert any("psutil" in n for n in s.notes)
        assert any("CPU temperature unavailable" in n for n in s.notes)
    finally:
        s.stop()


def test_nvml_wrapper_reads_through_the_library():
    import ctypes

    class Lib:
        def __init__(self):
            self.shutdown = 0

        def nvmlInit_v2(self):
            return 0

        def nvmlDeviceGetHandleByIndex_v2(self, i, handle):
            return 0

        def nvmlDeviceGetTemperature(self, h, sensor, out):
            ctypes.cast(out, ctypes.POINTER(ctypes.c_uint)).contents.value = 58
            return 0

        def nvmlDeviceGetUtilizationRates(self, h, out):
            return 999  # NVML_ERROR_UNKNOWN: load missing, temperature still good

        def nvmlShutdown(self):
            self.shutdown += 1

    from podle.screens.sensors import Nvml

    lib = Lib()
    n = Nvml(lib)
    assert n.read() == (58.0, None)
    n.close()
    assert lib.shutdown == 1


# --- workers ----------------------------------------------------------------------------------

class SlowTransport(DryRunScreenTransport):
    """A screen that takes `delay` per frame, or fails to open."""

    gate: threading.Event | None = None
    entered: threading.Event | None = None
    fail_open: bool = False

    def open(self):
        if self.fail_open:
            raise RuntimeError(f"screen {self.serial} is not attached")
        super().open()

    def write(self, f):
        if self.entered is not None:
            self.entered.set()
        if self.gate is not None:
            self.gate.wait(5)
        super().write(f)


class Factory:
    def __init__(self, **per_serial):
        self.made: dict[str, list] = {}
        self.per_serial = per_serial

    def __call__(self, serial):
        t = SlowTransport(serial)
        for k, v in self.per_serial.get(serial, {}).items():
            setattr(t, k, v)
        self.made.setdefault(serial, []).append(t)
        return t


class FakeCard:
    def __init__(self, size, max_jpeg):
        pass

    def identify(self, label, serial, index):
        return JPEG

    def stats(self, readings):
        return JPEG


def manager(factory, **kw):
    return ScreenManager(SCREENS, transport_factory=factory, card_factory=FakeCard, **kw)


def test_identify_reaches_every_screen_once():
    f = Factory()
    m = manager(f)
    m.start()
    try:
        m.set_mode("identify")
        for w in m.workers.values():
            assert w.wait_idle(IDLE_S)
        assert {s: sum(t.count for t in ts) for s, ts in f.made.items()} == {s.serial: 1 for s in SCREENS}
        assert all(st["mode"] == "identify" and st["frames"] == 1 for st in m.state()["screens"])
    finally:
        m.close()
    assert all(not t.is_open for ts in f.made.values() for t in ts)


def test_a_missing_screen_reports_its_error_and_never_blocks_the_others():
    f = Factory(**{"69F1BC42741E1666": {"fail_open": True}})
    m = manager(f)
    m.start()
    try:
        m.set_mode("identify")
        for w in m.workers.values():
            w.wait_idle(IDLE_S)
        st = {s["serial"]: s for s in m.state()["screens"]}
        assert st["69F1BC42741E1666"]["frames"] == 0
        assert "not attached" in st["69F1BC42741E1666"]["error"]
        assert st["B4835AD3CB160DA6"]["frames"] == 1 and st["E6920940141F0866"]["frames"] == 1
    finally:
        m.close()


def test_a_stuck_screen_holds_one_latest_frame_and_does_not_slow_the_others():
    gate, entered = threading.Event(), threading.Event()
    f = Factory(**{"69F1BC42741E1666": {"gate": gate, "entered": entered}})
    m = manager(f)
    m.start()
    try:
        m.set_mode("identify")
        assert entered.wait(5)  # the first frame is now stuck mid-write on that one screen
        start = time.perf_counter()
        for _ in range(19):
            m.set_mode("identify")  # returns at once: every submit is non-blocking
        assert time.perf_counter() - start < 1.0
        for serial in ("B4835AD3CB160DA6", "E6920940141F0866"):
            assert m.workers[serial].wait_idle(IDLE_S)
        stuck = m.workers["69F1BC42741E1666"]
        assert stuck._job is not None  # exactly one frame waiting, not twenty
        gate.set()
        assert stuck.wait_idle(IDLE_S)
        assert sum(t.count for t in f.made["69F1BC42741E1666"]) == 2  # the one in flight + the latest
        # Latest-only slots may coalesce the 20 submits on a free screen, so what is certain is that
        # each free screen went idle with a frame sent while the stuck one was still blocked.
        assert sum(t.count for t in f.made["B4835AD3CB160DA6"]) >= 1
        assert sum(t.count for t in f.made["E6920940141F0866"]) >= 1
    finally:
        gate.set()
        m.close()


def test_a_failed_screen_retries_after_a_back_off(monkeypatch):
    clock = FakeClock()
    f = Factory(**{"69F1BC42741E1666": {"fail_open": True}})
    w = ScreenWorker(ScreenStatus("69F1BC42741E1666", "side 1", 1), f, clock)
    w._send(JPEG, w._gen)
    assert w.status.error and w._retry_at == clock.t + 5.0
    f.per_serial = {}
    clock.t += 5.0
    w._send(JPEG, w._gen)
    assert w.status.error is None and w.status.frames == 1
    w.stop()


def test_a_failed_one_shot_frame_is_retried_after_the_back_off_without_another_click():
    clock = FakeClock()
    serial = "69F1BC42741E1666"
    f = Factory(**{serial: {"fail_open": True}})
    w = ScreenWorker(ScreenStatus(serial, "side 1", 1), f, clock)
    w.start()
    try:
        w.submit(JPEG)
        deadline = time.monotonic() + 5
        while not w.status.error and time.monotonic() < deadline:
            time.sleep(0.01)
        assert w.status.error and w.status.frames == 0
        assert w.wait_idle(IDLE_S)  # held for the retry, not work in flight
        f.per_serial = {}
        clock.t += 5.0
        w._wake.set()
        deadline = time.monotonic() + 5
        while not w.status.frames and time.monotonic() < deadline:
            time.sleep(0.01)
        assert w.status.frames == 1 and w.status.error is None
    finally:
        w.stop()


def test_a_newer_card_replaces_one_held_for_a_retry():
    clock = FakeClock()
    serial = "69F1BC42741E1666"
    f = Factory(**{serial: {"fail_open": True}})
    w = ScreenWorker(ScreenStatus(serial, "side 1", 1), f, clock)
    w.start()
    newer = JPEG + b"\x00"
    try:
        w.submit(JPEG)
        deadline = time.monotonic() + 5
        while not w.status.error and time.monotonic() < deadline:
            time.sleep(0.01)
        w.submit(newer)
        f.per_serial = {}
        clock.t += 5.0
        w._wake.set()
        deadline = time.monotonic() + 5
        while not w.status.frames and time.monotonic() < deadline:
            time.sleep(0.01)
        assert w.status.frames == 1
        assert f.made[serial][-1].frames[-1][512:512 + len(newer)] == newer
    finally:
        w.stop()


def test_off_drops_a_frame_held_for_a_retry_and_one_not_yet_sent():
    clock = FakeClock()
    serial = "69F1BC42741E1666"
    f = Factory(**{serial: {"fail_open": True}})
    m = ScreenManager([Screen(serial, "side 1")], transport_factory=f, card_factory=FakeCard, clock=clock)
    m.start()
    try:
        m.set_mode("identify")
        w = m.workers[serial]
        deadline = time.monotonic() + 5
        while not w.status.error and time.monotonic() < deadline:
            time.sleep(0.01)
        m.set_mode("off")
        f.per_serial = {}
        clock.t += 5.0
        w._wake.set()
        time.sleep(0.8)
        assert w.status.frames == 0 and w._job is None
        assert not any(t.count for t in f.made[serial])
        assert m.state()["screens"][0]["mode"] == "off"
    finally:
        m.close()


def test_off_clears_the_shown_error_and_an_empty_list_means_every_screen():
    f = Factory(**{s.serial: {"fail_open": True} for s in SCREENS})
    m = manager(f)
    m.start()
    try:
        m.set_mode("identify")
        deadline = time.monotonic() + 5
        while not all(st["error"] for st in m.state()["screens"]) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert all(st["error"] for st in m.state()["screens"])
        m.set_mode("off", [SCREENS[0].serial])
        by = {st["serial"]: st for st in m.state()["screens"]}
        assert by[SCREENS[0].serial]["error"] is None and by[SCREENS[1].serial]["error"]
        m.set_mode("off", [])
        assert all(st["error"] is None and st["mode"] == "off" for st in m.state()["screens"])
        assert all(w._job is None for w in m.workers.values())
    finally:
        m.close()


def test_an_empty_screen_list_is_refused_for_anything_but_off():
    for send in (False, True):
        m = manager(Factory(), send=send)
        with pytest.raises(ValueError):
            m.set_mode("identify", [])
        assert all(w._job is None and w.status.mode == "off" for w in m.workers.values())
        m.close()


def test_off_straight_after_a_click_sends_nothing():
    f = Factory()
    m = manager(f)
    try:  # workers not started: the frame is still waiting when Off arrives
        m.set_mode("identify")
        m.set_mode("off")
        assert all(w._job is None for w in m.workers.values())
        m.start()
        time.sleep(0.8)
        assert not any(t.count for ts in f.made.values() for t in ts)
    finally:
        m.close()


def test_a_live_manager_writes_only_to_one_named_screen():
    f = Factory()
    m = manager(f, send=True)
    m.start()
    try:
        for serials in (None, [], [s.serial for s in SCREENS], [SCREENS[0].serial, SCREENS[1].serial]):
            with pytest.raises(ValueError, match="exactly one screen"):
                m.set_mode("identify", serials)
        with pytest.raises(ValueError, match="no screen with serial"):
            m.set_mode("identify", ["DEADBEEF00000000"])
        assert not f.made and all(s["mode"] == "off" for s in m.state()["screens"])
        m.set_mode("identify", [SCREENS[2].serial])
        for w in m.workers.values():
            assert w.wait_idle(IDLE_S)
        assert list(f.made) == [SCREENS[2].serial]
        m.set_mode("off")  # off reaches every screen: it only stops sending
        assert all(s["mode"] == "off" for s in m.state()["screens"])
    finally:
        m.close()


def test_stats_refresh_is_bounded_to_once_a_second():
    with pytest.raises(ValueError, match="once every 1 s"):
        manager(Factory(), stats_interval=0.2)


def test_stats_mode_pushes_fresh_readings_on_each_tick():
    seen = []

    class Recording(FakeCard):
        def stats(self, readings):
            seen.append(dict(readings))
            return JPEG

    class Readings:
        notes = []

        def __init__(self):
            self.n = 0

        def start(self): pass
        def stop(self): pass

        def read(self):
            self.n += 1
            return {"cpu_temp": None, "cpu_load": float(self.n), "gpu_temp": 50.0, "gpu_load": 10.0}

    m = ScreenManager(SCREENS[:1], transport_factory=Factory(), card_factory=Recording, sensors=Readings())
    m.set_mode("stats")
    m.tick()
    m.tick()
    assert [r["cpu_load"] for r in seen] == [1.0, 2.0, 3.0]  # a fresh read for every card
    assert all(r["cpu_temp"] is None for r in seen)
    m.set_mode("off")
    n = len(seen)
    m.tick()
    assert len(seen) == n  # off sends nothing more
    m.close()


def test_an_unknown_mode_or_serial_is_refused():
    m = manager(Factory())
    with pytest.raises(ValueError, match="screen mode"):
        m.set_mode("flash")
    with pytest.raises(ValueError, match="no screen with serial"):
        m.set_mode("identify", ["DEADBEEF00000000"])
    m.close()


def test_the_screens_never_send_unless_asked(monkeypatch):
    import podle.outputs.tl_lcd as transport

    def refuse(*a, **kw):
        raise AssertionError("a dry-run manager must not open USB")

    monkeypatch.setattr(transport, "UsbScreenTransport", refuse)
    monkeypatch.setattr(transport, "list_screens", refuse)
    m = ScreenManager(SCREENS, card_factory=FakeCard)
    m.start()
    try:
        m.set_mode("identify")
        for w in m.workers.values():
            assert w.wait_idle(IDLE_S)
        assert all(s["frames"] == 1 and s["error"] is None for s in m.state()["screens"])
        assert m.state()["sending"] is False
    finally:
        m.close()


# --- devices.toml -------------------------------------------------------------------------------

def test_devices_toml_names_the_three_fan_screens():
    assert [s.serial for s in load_screens()] == [s.serial for s in SCREENS]


@pytest.mark.parametrize("body, message", [
    ('[[screen]]\nserial = "nope"\nlabel = "x"\n', "not a USB serial"),
    ('[[screen]]\nserial = "69F1BC42741E1666"\n', "needs a label"),
    ('[[screen]]\nserial = "69F1BC42741E1666"\nlabel = "a"\n[[screen]]\nserial = "69f1bc42741e1666"\nlabel = "b"\n',
     "share a serial"),
])
def test_bad_screen_entries_are_refused(tmp_path, body, message):
    p = tmp_path / "devices.toml"
    p.write_text(body)
    with pytest.raises(ValueError, match=message):
        load_screens(p)


# --- CLI ----------------------------------------------------------------------------------------

def test_screens_phone_is_in_the_cli_help(capsys):
    from podle.cli import main

    with pytest.raises(SystemExit) as e:
        main(["screens", "phone", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "--send" in out and "--port" in out
    assert "--host" not in out and "--open" not in out


def test_screens_identify_is_a_dry_run_by_default(capsys, monkeypatch):
    import podle.outputs.tl_lcd as transport
    from podle.cli import main

    monkeypatch.setattr(transport, "UsbScreenTransport", lambda *a: pytest.fail("dry run opened USB"))
    assert main(["screens", "identify"]) == 0
    out = capsys.readouterr().out
    assert "dry run (frames built and checked, nothing sent)" in out
    assert out.count("1 frame(s)") == 3


def test_send_needs_exactly_one_named_screen(capsys):
    from podle.cli import main

    assert main(["screens", "identify", "--send"]) == 1
    assert "one screen at a time" in capsys.readouterr().err
    assert main(["screens", "identify", "--send", "--serial", "DEADBEEF00000000"]) == 1
    assert "no [[screen]] with serial" in capsys.readouterr().err


def test_send_goes_to_the_one_named_screen_only(capsys, monkeypatch):
    import podle.outputs.tl_lcd as transport
    from podle.cli import main

    opened = []

    class Usb(DryRunScreenTransport):
        def open(self):
            opened.append(self.serial)
            super().open()

    monkeypatch.setattr(transport, "UsbScreenTransport", Usb)
    assert main(["screens", "identify", "--send", "--serial", "e6920940141f0866"]) == 0
    assert opened == ["E6920940141F0866"]
    assert "SENDING to the screen" in capsys.readouterr().out


def test_stats_ticks_do_not_grow_memory():
    """A long stats run renders and frames a card per screen every second: it must not leak."""

    class Counting(DryRunScreenTransport):
        def write(self, f):  # checks the frame like the real one, keeps no copy
            frame.check_frame(f)
            self.count += 1

    # Real cards and frames, no USB. The test drives every tick itself: the manager's own stats loop
    # would keep feeding the workers in the background, so on a slow machine they would never go idle.
    m = ScreenManager(SCREENS, transport_factory=Counting, stats_interval=3600.0)
    m.start()

    def run(n):
        for _ in range(n):
            m.tick()
            for w in m.workers.values():
                assert w.wait_idle(IDLE_S)

    try:
        m.set_mode("stats")
        tracemalloc.start()
        try:
            # Warm up first: each screen keeps its latest card's JPEG, and Pillow caches glyphs.
            # Those are bounded; what must not happen is growth from one window of ticks to the next.
            run(20)
            before = tracemalloc.get_traced_memory()[0]
            sent = [w.status.frames for w in m.workers.values()]
            run(40)
            grown = tracemalloc.get_traced_memory()[0] - before
        finally:
            tracemalloc.stop()
    finally:
        m.close()
    # Every measured tick really rendered and framed a card on every screen, so the window measured work.
    assert [w.status.frames - n for w, n in zip(m.workers.values(), sent)] == [40] * len(SCREENS)
    assert grown < 64 * 1024, f"stats ticks grew memory by {grown} bytes"


def test_the_usb_transport_opens_only_its_own_serial_and_says_why_it_cannot(monkeypatch):
    import usb.util

    import podle.outputs.tl_lcd as tl_lcd

    class Dev:
        def __init__(self, name):
            self.name, self.writes = name, []

        def write(self, ep, data, timeout):
            self.writes.append((ep, len(data)))
            return len(data)

        def read(self, ep, n, timeout):
            raise OSError("timeout")  # the reply is drained, never required

    mine, other = Dev("mine"), Dev("other")
    claimed, disposed = [], []
    monkeypatch.setattr(usb.util, "claim_interface", lambda d, i: claimed.append((d.name, i)))
    monkeypatch.setattr(usb.util, "release_interface", lambda d, i: None)
    monkeypatch.setattr(usb.util, "dispose_resources", lambda d: disposed.append(d.name))
    monkeypatch.setattr(tl_lcd, "list_screens", lambda dll=None: [("B4835AD3CB160DA6", other), ("E6920940141F0866", mine)])
    t = tl_lcd.UsbScreenTransport("e6920940141f0866")
    t.open()
    assert claimed == [("mine", 0)] and disposed == ["other"]
    t.write(frame.FrameBuilder().build(JPEG, 0))
    assert mine.writes == [(tl_lcd.EP_OUT, frame.TRANSFER_LEN)] and other.writes == []
    with pytest.raises(PermissionError):
        t.write(bytes(frame.TRANSFER_LEN))  # no JPEG at 512: refused before USB
    t.close()
    assert disposed == ["other", "mine"]

    monkeypatch.setattr(tl_lcd, "list_screens", lambda dll=None: [(None, other)])
    with pytest.raises(RuntimeError, match="not attached; 1 attached screen.*would not give their serial"):
        tl_lcd.UsbScreenTransport("E6920940141F0866").open()


# --- the photo ----------------------------------------------------------------------------------

def _banded(tmp_path, size=(1200, 600), name="wide.png", disc=(255, 255, 255)):
    """A wide image: red side bands that a centre crop must cut off, a white disc that must stay round."""
    from PIL import Image, ImageDraw

    w, h = size
    im = Image.new("RGB", size, (255, 0, 0))
    side = min(w, h)
    left, top = (w - side) // 2, (h - side) // 2
    d = ImageDraw.Draw(im)
    d.rectangle((left, top, left + side - 1, top + side - 1), fill=(0, 0, 255))
    r = side // 4
    cx, cy = w // 2, h // 2
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=disc)
    path = tmp_path / name
    im.save(path)
    return path


@pytest.mark.parametrize("size", [(1200, 600), (600, 1200), (2505, 2505), (300, 300)])
def test_the_photo_is_centre_cropped_and_scaled_never_stretched(tmp_path, size):
    from podle.screens.render import load_photo

    path = _banded(tmp_path, size)
    im = _image(Card().photo(load_photo(path))).convert("RGB")
    assert im.size == (400, 400)
    px = im.load()
    reddish = sum(1 for y in range(0, 400, 4) for x in range(0, 400, 4) if px[x, y][0] > 180 and px[x, y][2] < 80)
    assert reddish == 0, "the bands outside the centre square were cropped off"
    # The disc stays round: as wide as it is tall, a quarter of the panel in radius.
    white = [(x, y) for y in range(400) for x in range(400) if min(px[x, y]) > 200]
    xs, ys = [x for x, _ in white], [y for _, y in white]
    width, height = max(xs) - min(xs), max(ys) - min(ys)
    assert abs(width - height) <= 4 and abs(width - 200) <= 6


def test_the_photo_respects_exif_rotation(tmp_path):
    from PIL import Image

    from podle.screens.render import load_photo

    im = Image.new("RGB", (400, 200), (0, 0, 255))
    exif = Image.Exif()
    exif[0x0112] = 6  # stored sideways: show it rotated 90 degrees
    path = tmp_path / "turned.jpg"
    im.save(path, exif=exif)
    assert load_photo(path).size == (200, 400)


def test_the_source_photo_is_only_ever_read(tmp_path):
    from podle.screens.render import load_photo

    path = _banded(tmp_path)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    Card().photo(load_photo(path))
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert [p.name for p in tmp_path.iterdir()] == ["wide.png"]


def test_a_huge_or_unreadable_photo_is_refused(tmp_path, monkeypatch):
    from podle.screens import render

    with pytest.raises(FileNotFoundError):
        render.load_photo(tmp_path / "nope.jpg")
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not an image")
    with pytest.raises(Exception):
        render.load_photo(bad)
    monkeypatch.setattr(render, "MAX_SOURCE_PIXELS", 100)
    with pytest.raises(ValueError, match="at most 100 pixels"):
        render.load_photo(_banded(tmp_path))


def test_photo_mode_sends_the_picture_to_every_screen_and_decodes_it_once(tmp_path):
    path = _banded(tmp_path)
    loads = []

    def loader(p):
        from podle.screens.render import load_photo

        loads.append(p)
        return load_photo(p)

    screens = [Screen(s.serial, s.label, path) for s in SCREENS]
    f = Factory()
    m = ScreenManager(screens, transport_factory=f, photo_loader=loader)
    m.start()
    try:
        m.set_mode("photo")
        for w in m.workers.values():
            assert w.wait_idle(IDLE_S)
        assert loads == [path]
        sent = [t.frames[-1][frame.ENCRYPTED_HEADER_LEN:] for ts in f.made.values() for t in ts]
        assert len(sent) == 3 and len(set(sent)) == 1  # the same picture on all three (headers carry a clock)
        assert all(s["mode"] == "photo" for s in m.state()["screens"])
    finally:
        m.close()


def test_photo_mode_with_no_image_or_a_broken_one_changes_no_screen(tmp_path):
    m = ScreenManager(SCREENS, transport_factory=Factory(), card_factory=FakeCard)
    with pytest.raises(ValueError, match="no image set for side 1, side 2, rear LCD"):
        m.set_mode("photo")
    broken = [Screen(s.serial, s.label, tmp_path / "gone.jpg") for s in SCREENS]
    m = ScreenManager(broken, transport_factory=Factory(), card_factory=FakeCard)
    m.set_mode("identify")
    with pytest.raises(FileNotFoundError):
        m.set_mode("photo")
    assert all(s["mode"] == "identify" for s in m.state()["screens"])
    m.close()


def test_no_picture_is_named_in_git_the_pc_chooses_it(tmp_path, monkeypatch):
    """devices.toml names no picture; --image wins over state/screens.toml, and with neither there is none."""
    from podle.config import screen_image

    assert all(s.image is None for s in load_screens())
    toml = (Path(__file__).parents[1] / "devices.toml").read_text()
    assert not any(ext in toml.lower() for ext in (".jpg", ".jpeg", ".png", "pictures"))
    monkeypatch.setenv("PODLE_HOME", str(tmp_path))
    assert screen_image() is None
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "screens.toml").write_text("image = 'C:\\Users\\me\\Pictures\\new.jpg'\n")
    assert str(screen_image()) == r"C:\Users\me\Pictures\new.jpg"
    (tmp_path / "state" / "screens.toml").write_text('image = "pics/new.jpg"\n')
    assert screen_image() == tmp_path / "state" / "pics" / "new.jpg"
    assert screen_image(tmp_path / "flag.jpg") == tmp_path / "flag.jpg"
    with pytest.raises(ValueError, match="needs a file path"):
        screen_image("  ")
    (tmp_path / "state" / "screens.toml").write_text("image = 3\n")
    with pytest.raises(ValueError, match="image must be a file path"):
        screen_image()


@pytest.mark.parametrize("body", [
    '[screens]\nimage = "a.jpg"\n[[screen]]\nserial = "69F1BC42741E1666"\nlabel = "a"\n',
    '[[screen]]\nserial = "69F1BC42741E1666"\nlabel = "a"\nimage = "own.jpg"\n',
])
def test_a_picture_in_devices_toml_is_refused(tmp_path, body):
    p = tmp_path / "devices.toml"
    p.write_text(body)
    with pytest.raises(ValueError, match="chosen on this PC"):
        load_screens(p)


def test_screens_photo_shows_exactly_the_picture_it_is_given(tmp_path, monkeypatch, capsys):
    """--image beats state/screens.toml, and with no flag the toml's picture is the one sent.

    The oracle is the picture's own centre colour, read back out of the JPEG that reached the screen.
    A CLI that ignored --image (or ignored the toml) would send the other colour.
    """
    import io

    from PIL import Image

    from podle.cli import main
    from podle.outputs import tl_lcd

    picked = _banded(tmp_path, (900, 600), "picked.png", disc=(0, 200, 0))
    other = _banded(tmp_path, (600, 900), "other.png", disc=(230, 230, 0))
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "screens.toml").write_text(f"image = {str(other)!r}\n")
    sent = []

    class Recording(DryRunScreenTransport):
        def write(self, f):
            super().write(f)
            sent.append(bytes(f[frame.ENCRYPTED_HEADER_LEN:]))

    monkeypatch.setattr(tl_lcd, "DryRunScreenTransport", Recording)
    import podle.config as config

    monkeypatch.setattr(config, "home", lambda: tmp_path)
    (tmp_path / "devices.toml").write_text((Path(__file__).parents[1] / "devices.toml").read_text())

    def centre(jpeg):
        im = Image.open(io.BytesIO(jpeg)).convert("RGB")
        return im.getpixel((im.width // 2, im.height // 2))

    assert main(["screens", "photo", "--serial", "E6920940141F0866", "--image", str(picked)]) == 0
    assert main(["screens", "photo", "--serial", "E6920940141F0866"]) == 0  # no flag: state/screens.toml
    assert len(sent) == 2 and sent[0] != sent[1]
    first, second = centre(sent[0]), centre(sent[1])
    assert first[1] > 150 and first[0] < 80 and first[2] < 80, first  # green: the --image picture
    assert second[0] > 150 and second[1] > 150 and second[2] < 80, second  # yellow: state/screens.toml


def test_screens_photo_with_an_unreadable_image_says_so_and_exits_1(tmp_path, monkeypatch, capsys):
    from podle.cli import main
    import podle.config as config

    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not an image")
    monkeypatch.setattr(config, "home", lambda: tmp_path)
    (tmp_path / "devices.toml").write_text((Path(__file__).parents[1] / "devices.toml").read_text())
    assert main(["screens", "photo", "--image", str(bad)]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("error:") and "Traceback" not in captured.err


def test_screens_list_releases_every_usb_handle(monkeypatch, capsys):
    import podle.outputs.h2s_lcd as h2s_lcd
    import podle.outputs.tl_lcd as tl_lcd
    from podle.cli import main

    disposed = []
    devs = [("69F1BC42741E1666", object()), (None, object())]
    monkeypatch.setattr(tl_lcd, "list_screens", lambda *a: devs)
    monkeypatch.setattr(tl_lcd, "_dispose", lambda d: disposed.append(d))
    monkeypatch.setattr(h2s_lcd, "list_h2s", lambda *a: [])
    assert main(["screens", "list"]) == 0
    assert disposed == [d for _, d in devs]


def test_screens_list_reports_a_failed_cooler_enumeration_instead_of_none_attached(monkeypatch, capsys):
    import podle.outputs.h2s_lcd as h2s_lcd
    import podle.outputs.tl_lcd as tl_lcd
    from podle.cli import main

    def broken(*a):
        raise OSError("usb backend exploded")

    monkeypatch.setattr(tl_lcd, "list_screens", lambda *a: [])
    monkeypatch.setattr(h2s_lcd, "list_h2s", broken)
    assert main(["screens", "list"]) == 1
    out = capsys.readouterr()
    assert "usb backend exploded" in out.err and "HydroShift II LCD-S screen(s) attached" not in out.out


def test_two_screens_with_one_serial_are_refused_and_every_handle_released(monkeypatch):
    import podle.outputs.tl_lcd as tl_lcd

    disposed, claimed = [], []
    a, b, c = object(), object(), object()
    monkeypatch.setattr(tl_lcd, "list_screens", lambda dll=None: [("E6920940141F0866", a), ("E6920940141F0866", b), ("B4835AD3CB160DA6", c)])
    monkeypatch.setattr(tl_lcd, "_dispose", lambda d: disposed.append(d))
    import usb.util

    monkeypatch.setattr(usb.util, "claim_interface", lambda d, i: claimed.append(d))
    with pytest.raises(RuntimeError, match="refusing to guess"):
        tl_lcd.UsbScreenTransport("E6920940141F0866").open()
    assert disposed == [a, b, c] and claimed == []


def test_a_send_that_fails_after_off_leaves_the_screen_with_no_error():
    serial = "69F1BC42741E1666"
    gate, entered = threading.Event(), threading.Event()

    class Failing(SlowTransport):
        def write(self, f):
            self.entered.set()
            self.gate.wait(5)
            raise OSError("pipe broke")

    def factory(s):
        t = Failing(s)
        t.gate, t.entered = gate, entered
        return t

    m = ScreenManager([Screen(serial, "side 1")], transport_factory=factory, card_factory=FakeCard)
    m.start()
    try:
        m.set_mode("identify")
        assert entered.wait(5)
        m.set_mode("off")
        gate.set()
        time.sleep(0.3)
        st = m.state()["screens"][0]
        assert st["mode"] == "off" and st["error"] is None
    finally:
        gate.set()
        m.close()


def test_a_stats_renderer_bug_is_shown_only_on_screens_in_stats_mode():
    class Broken(FakeCard):
        def stats(self, readings):
            raise RuntimeError("boom")

    m = ScreenManager(SCREENS, transport_factory=Factory(), card_factory=Broken, stats_interval=1.0)
    m.workers[SCREENS[0].serial].status.mode = "stats"
    m.workers[SCREENS[1].serial].status.mode = "identify"
    m.start()
    try:
        deadline = time.monotonic() + 5
        while not m.workers[SCREENS[0].serial].status.error and time.monotonic() < deadline:
            time.sleep(0.05)
        by = {st["serial"]: st for st in m.state()["screens"]}
        assert "boom" in by[SCREENS[0].serial]["error"]
        assert by[SCREENS[1].serial]["error"] is None and by[SCREENS[2].serial]["error"] is None
    finally:
        m.close()


def test_identify_number_is_the_screens_place_in_devices_toml_when_one_is_picked(tmp_path):
    from podle.config import load_screens

    toml = tmp_path / "devices.toml"
    toml.write_text("".join(f'[[screen]]\nserial = "{s.serial}"\nlabel = "{s.label}"\n' for s in SCREENS))
    picked = [s for s in load_screens(toml) if s.serial == "E6920940141F0866"]
    numbers = []

    class Recording(FakeCard):
        def identify(self, label, serial, index):
            numbers.append(index)
            return JPEG

    m = ScreenManager(picked, transport_factory=Factory(), card_factory=Recording)
    m.set_mode("identify")
    assert numbers == [3]


def test_a_card_that_fails_to_render_leaves_every_screen_unchanged():
    class Failing(FakeCard):
        calls = 0

        def stats(self, readings):
            Failing.calls += 1
            if Failing.calls == 2:
                raise ValueError("render failed")
            return JPEG

    f = Factory()
    m = ScreenManager(SCREENS, transport_factory=f, card_factory=Failing)
    with pytest.raises(ValueError):
        m.set_mode("stats")
    assert all(st["mode"] == "off" for st in m.state()["screens"])
    assert all(w._job is None for w in m.workers.values())


def test_a_loop_holds_its_rate_and_off_stops_it():
    class Clock:
        def __init__(self):
            self.now = 1000.0

        def __call__(self):
            return self.now

    clock = Clock()
    rec = Factory()
    w = ScreenWorker(ScreenStatus("69F1BC42741E1666", "side 1", 1), rec, clock)
    w.start()
    try:
        first, second = b"\xff\xd8\xff" + b"a" * 20, b"\xff\xd8\xff" + b"b" * 20
        gen = w.submit(first)
        assert w.wait_idle(IDLE_S)
        assert rec.made["69F1BC42741E1666"][0].count == 1
        w.adopt(gen, ((first, 2), (second, 1)))  # 2 ticks then 1 at 8 fps
        deadline = time.monotonic() + 2
        while rec.made["69F1BC42741E1666"][0].count < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert rec.made["69F1BC42741E1666"][0].count == 2  # the shown frame, then the loop's first
        assert w.wait_idle(IDLE_S)
        clock.now += 0.24  # just under 2/8 s: still holding the first frame
        w._wake.set()
        time.sleep(0.05)
        assert rec.made["69F1BC42741E1666"][0].count == 2
        clock.now += 0.02
        w._wake.set()
        deadline = time.monotonic() + 2
        while rec.made["69F1BC42741E1666"][0].count < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert rec.made["69F1BC42741E1666"][0].count == 3
        w.cancel()
        clock.now += 1
        w._wake.set()
        time.sleep(0.05)
        assert rec.made["69F1BC42741E1666"][0].count == 3
    finally:
        w.stop()
