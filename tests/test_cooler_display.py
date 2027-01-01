"""The default cooler screen: a profile without `[lcd]` shows live PC readings in its own colours.

Every block is also a pump command, so each test that sends one checks the pump code in all of them.
Byte offsets are from data/hydroshift-lcd/report.md. Nothing touches USB.
"""

import threading
import time
from typing import ClassVar

import pytest

from podle.config import hex_to_rgb, list_profiles, load_devices, load_profile, rgb_to_hex
from podle.control import Controller
from podle.outputs.wireless import WirelessOutput
from podle.screens.sensors import STALE_S, Sensors
from podle.signals import SIGNALS
from podle.themes import build_params, load_theme
from podle.wireless import aio
from podle.wireless.aio import pump_code_of
from podle.wireless.cooler import contrast_on_black, default_display, readable, text_colors
from podle.wireless.transport import DryRunTransport

from conftest import PUMP_AND_STRIMERS, stub_encode
from test_serve import StubSignal
from test_wireless_output import Clock, fake_registry

ALL = {"cpu_temp": None, "cpu_load": 37.0, "gpu_temp": 61.0, "gpu_load": 82.0}
WCAG_AA = 4.5
PARAM = 18  # aio_param starts at this RF byte
PUMP_PAGE, CPU_TEMP, CPU_LOAD, GPU_TEMP, GPU_LOAD, FAN = range(7, 13)  # its page switches


@pytest.fixture(autouse=True)
def no_leftover_owner():
    yield
    aio._managed.clear()


def blocks(transport) -> list[bytes]:
    """The 32-byte settings of every pump block sent, after checking the pump speed in each one."""
    pk = [bytes(p) for p in transport.packets]
    sent = [b"".join(p[4:] for p in pk[i : i + 4]) for i in range(len(pk)) if pk[i][1] == 0 and pk[i][5] == 0x21]
    return [p[PARAM : PARAM + 32] for p in sent]


def codes(transport) -> set[int]:
    return {(b[28] << 8) | b[29] for b in blocks(transport)}


def colors(block: bytes) -> tuple:
    return tuple(block[14:17]), tuple(block[18:21]), tuple(block[22:25])


def pages(block: bytes) -> list[int]:
    return [i for i in range(7, 13) if block[i]]


def dry_output(devices, *args, **kw):
    kw = {"rf_devices": fake_registry(devices), **kw, "settle_s": 0.0}
    out = stub_encode(WirelessOutput(devices, *args, **kw))
    out._upload_device = lambda *a: None
    return out


class Rig:
    """A controller over a dry-run wireless output, as `illuminate serve` wires them."""

    def __init__(self, slug, readings, lcd=True):
        devices = load_devices()
        self.readings = readings
        self.transport = DryRunTransport()
        self.clock = Clock()
        self.ctl = Controller(devices, make_signal=StubSignal, lcd=lcd)
        self.ctl.switch(slug)
        self.out = dry_output(
            devices, self.ctl.theme, self.ctl.loop_render, self.ctl.wireless_params(),
            targets=self.ctl.profile.wireless.get("targets"),
            lcd=(self.ctl.profile.lcd or None) if lcd else None, leave_pump=not lcd,
            readings=(lambda: self.readings) if lcd else None,
            transport_factory=lambda: self.transport, clock=self.clock,
        )
        self.ctl.attach_wireless(self.out)
        self.out.open()

    def periodic(self) -> bytes:
        """The next block of the once-a-second update."""
        before = len(blocks(self.transport))
        self.clock.t += self.out.lcd_interval
        self.out.send({})
        end = time.time() + 5
        while len(blocks(self.transport)) == before and time.time() < end:
            time.sleep(0.005)
        assert len(blocks(self.transport)) == before + 1, list(self.out.stats.errors)
        return blocks(self.transport)[-1]

    def close(self):
        self.out.close()
        self.ctl.close()


@pytest.fixture
def rig():
    made = []

    def make(slug="neon-runner", readings=ALL, **kw):
        made.append(Rig(slug, readings, **kw))
        return made[-1]

    yield make
    for r in made:
        r.close()


# --- what it shows ------------------------------------------------------------------------------


def test_a_profile_without_lcd_sends_live_pages_at_the_default_pump_speed(rig):
    r = rig()
    r.out.upload_current()
    (first,) = blocks(r.transport)
    assert first[:4] == bytes([0, 37, 61, 82])
    assert first[6] == 2  # seconds per page
    assert pages(first) == [PUMP_PAGE, CPU_LOAD, GPU_TEMP, GPU_LOAD]  # no CPU temperature, no fan speed
    assert (first[25], first[27], first[30]) == (100, 0, 0)  # brightness, design, rotation
    r.readings = {**ALL, "cpu_load": 5.0, "gpu_temp": 70.0}
    assert r.periodic()[:4] == bytes([0, 5, 70, 82])
    assert codes(r.transport) == {90}


@pytest.mark.parametrize("missing, page", [("cpu_load", CPU_LOAD), ("gpu_temp", GPU_TEMP), ("gpu_load", GPU_LOAD)])
def test_a_missing_reading_hides_its_page_until_it_is_back(rig, missing, page):
    r = rig(readings={**ALL, missing: None})
    block = r.periodic()
    assert page not in pages(block) and len(pages(block)) == 3
    r.readings = ALL
    assert page in pages(r.periodic())
    assert codes(r.transport) == {90}


def test_with_no_readings_only_the_water_page_is_left(rig):
    r = rig(readings=dict.fromkeys(ALL))
    assert pages(r.periodic()) == [PUMP_PAGE]
    assert codes(r.transport) == {90}


def test_a_real_zero_is_shown(rig):
    r = rig(readings={**ALL, "gpu_load": 0.0})
    block = r.periodic()
    assert GPU_LOAD in pages(block) and block[3] == 0


def test_stale_sensor_values_hide_their_pages(rig):
    class Gpu:
        def read(self):
            return 61.0, 82.0

    clock = Clock()
    sensors = Sensors(gpu=None, cpu_load=None, clock=clock)
    sensors._gpu, sensors._cpu_load = Gpu(), lambda: 37.0
    sensors.poll()
    r = rig()
    r.out._live_readings = sensors.read
    assert pages(r.periodic()) == [PUMP_PAGE, CPU_LOAD, GPU_TEMP, GPU_LOAD]
    clock.t += STALE_S + 0.1
    assert pages(r.periodic()) == [PUMP_PAGE]


def test_the_reading_is_taken_when_the_block_is_written_not_when_it_is_queued(rig):
    r = rig()
    job = r.out._lcd_job(r.out.pump, r.out.lcd, r.out.lcd_slots, {})
    r.readings = {**ALL, "gpu_temp": None}
    r.out._write_lcd(r.out.rf, job)
    assert GPU_TEMP not in pages(blocks(r.transport)[-1])


def test_cpu_load_never_starts_with_a_false_zero(monkeypatch):
    """psutil keeps its counter per thread, so the sensor thread's first call always says 0."""
    psutil = pytest.importorskip("psutil")
    called = set()

    def cpu_percent(interval):
        first = threading.get_ident() not in called
        called.add(threading.get_ident())
        return 0.0 if first else 42.0

    monkeypatch.setattr(psutil, "cpu_percent", cpu_percent)
    s = Sensors(gpu=None, interval=0.01)
    s.start()
    try:
        seen = set()
        end = time.time() + 5
        while 42.0 not in seen and time.time() < end:
            seen.add(s.read()["cpu_load"])
        assert seen <= {None, 42.0} and 42.0 in seen
    finally:
        s.stop()


# --- colours ------------------------------------------------------------------------------------


def palette_of(slug) -> dict:
    p = load_profile(slug)
    theme = load_theme(p.theme)
    return build_params(theme, load_devices(), p.palette, p.params)["palette"]


@pytest.mark.parametrize("color, ratio", [("#000000", 1.0), ("#FFFFFF", 21.0), ("#FF0000", 5.25), ("#0000FF", 2.44),
                                          ("#808080", 5.32)])
def test_contrast_matches_published_wcag_ratios_on_black(color, ratio):
    assert contrast_on_black(hex_to_rgb(color)) == pytest.approx(ratio, abs=0.005)


@pytest.mark.parametrize("slug", list_profiles())
def test_every_shipped_profile_is_readable_on_black(slug):
    display = default_display(palette_of(slug))
    shown = (display.label_rgb, display.value_rgb, display.unit_rgb)
    assert all(contrast_on_black(c) >= WCAG_AA for c in shown), [rgb_to_hex(c) for c in shown]
    assert display.pump_code is None  # the composer's default, so a managed pump can use it too
    assert len(set(shown)) == 3


def test_neon_runner_uses_its_own_colours():
    assert [rgb_to_hex(c) for c in text_colors(palette_of("neon-runner").values())] == ["#00E5FF", "#FFE8B0", "#FF2BD6"]


@pytest.mark.parametrize("color", ["#000000", "#000001", "#0000FF", "#290215", "#1A0B4E", "#FF0000", "#808080", "#FFFFFF"])
def test_any_colour_ends_up_readable(color):
    out = readable(hex_to_rgb(color))
    assert contrast_on_black(out) >= WCAG_AA and all(0 <= c <= 255 for c in out)
    if contrast_on_black(hex_to_rgb(color)) >= WCAG_AA:
        assert rgb_to_hex(out) == color  # left alone


@pytest.mark.parametrize("names", [[], ["#FF9ED8"], ["#FF9ED8", "#FFFFFF"]])
def test_short_palettes_still_give_three_colours(names):
    shown = text_colors([hex_to_rgb(c) for c in names])
    assert len(shown) == 3 and all(contrast_on_black(c) >= WCAG_AA for c in shown)


def test_a_profile_switch_recolours_the_screen(rig):
    r = rig()
    before = colors(r.periodic())
    r.ctl.switch("sakura")
    switched = blocks(r.transport)[-1]  # sent with the switch itself
    sakura = ((0xFF, 0x9E, 0xD8), (0xFF, 0xF1, 0xE6), (0x5C, 0xE1, 0xE6))
    assert colors(switched) == sakura != before
    assert colors(r.periodic()) == colors(switched)
    assert codes(r.transport) == {90}


def test_a_live_colour_change_reaches_the_next_block(rig):
    r = rig()
    r.ctl.set_palette("neon-runner", {"ice": "#00FF40"})
    assert colors(r.periodic())[0] == (0x00, 0xFF, 0x40)
    assert codes(r.transport) == {90}


# --- what still wins ----------------------------------------------------------------------------


def test_an_explicit_lcd_table_keeps_its_slots_and_colours(rig):
    r = rig(PUMP_AND_STRIMERS)
    r.ctl.engine.signal_values.update(level=0.5, bass=0.25, mid=0.1, treble=0.0)
    block = r.periodic()
    assert block[:4] == bytes([50, 25, 10, 0])
    assert pages(block) == [PUMP_PAGE, CPU_TEMP, CPU_LOAD, GPU_TEMP, GPU_LOAD]
    assert colors(block) == ((0xFF, 0x9E, 0xD8), (0xFF, 0xF1, 0xE6), (0x5C, 0xE1, 0xE6))
    r.ctl.switch("neon-runner")  # and back to the live readings
    assert blocks(r.transport)[-1][:4] == bytes([0, 37, 61, 82])
    assert codes(r.transport) == {90}


def test_no_lcd_sends_no_block_on_any_path(rig):
    r = rig(lcd=False)
    r.out.upload_current()
    r.ctl.switch("sakura")
    r.ctl.set_palette("sakura", {"pink": "#FF0000"})
    r.clock.t += 5
    r.out.send({})
    time.sleep(0.1)
    assert r.out.lcd is None and r.out.display_pump_code is None
    assert blocks(r.transport) == []


def test_leave_pump_ignores_readings_passed_by_mistake():
    out = dry_output(load_devices(), None, lambda *a: None, {}, leave_pump=True, readings=lambda: ALL)
    assert out.lcd is None


def test_an_untargeted_pump_gets_no_default_screen():
    out = dry_output(load_devices(), None, lambda *a: None, {}, targets=["strimer"], readings=lambda: ALL)
    assert out.lcd is None and out.display_pump_code is None


def test_managed_cooling_owns_the_speed_and_shows_the_same_screen(rig):
    r = rig()
    r.out.manage_pump("cooling")
    r.out.upload_current()
    r.clock.t += 5
    r.out.send({})
    time.sleep(0.05)
    assert blocks(r.transport) == []  # lighting sends none of its own
    assert r.ctl.state()["wireless"]["pump_code"] is None
    for code in (0, 45, 90):
        r.out.write_cooling([], code)
        block = blocks(r.transport)[-1]
        assert block[:4] == bytes([0, 37, 61, 82]) and CPU_TEMP not in pages(block)
        assert pump_code_of(bytes(PARAM) + block) == code


def test_the_site_is_told_the_pump_speed_the_screen_holds(rig):
    assert rig().ctl.state()["wireless"]["pump_code"] == 90


# --- the commands -------------------------------------------------------------------------------


class FakeSensors:
    made: ClassVar[list] = []

    def __init__(self):
        self.started = self.stopped = 0
        self.notes = ["CPU temperature unavailable: no trusted source"]
        self.made.append(self)

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def read(self):
        return ALL


@pytest.fixture
def command(monkeypatch):
    from podle import cli

    transport = DryRunTransport()
    monkeypatch.setattr(FakeSensors, "made", [])
    monkeypatch.setattr(cli, "Sensors", FakeSensors)
    monkeypatch.setattr(cli, "WirelessOutput",
                        lambda devices, *a, **kw: dry_output(devices, *a, **kw, transport_factory=lambda: transport))
    for name in [n for n in SIGNALS if n != "clock"]:  # a CI runner has no audio device
        monkeypatch.setitem(SIGNALS, name, lambda name=name: StubSignal(name))

    def run(*argv):
        assert cli.main([*argv, "--port", "0"]) == 0
        (sensors,) = FakeSensors.made or [None]
        return transport, sensors

    return run


SERVE = ("serve", "neon-runner", "--dry-run", "--duration", "0.3")
RUN = ("run", "neon-runner", "-o", "wireless", "--duration", "0.3")


SENDING = [("serve", "neon-runner", "--duration", "0.3"), (*RUN, "--send")]


@pytest.mark.parametrize("argv, sending", [(SERVE, False), (RUN, False), *((argv, True) for argv in SENDING)])
def test_a_plain_run_shows_the_screen_and_says_what_happens_to_the_pump(command, argv, sending, capsys):
    transport, sensors = command(*argv)
    assert blocks(transport) and codes(transport) == {90}
    assert all(b[:4] == bytes([0, 37, 61, 82]) for b in blocks(transport))
    assert sensors.started == 1 and sensors.stopped >= 1
    said = capsys.readouterr().out
    assert ("pump held at about 3000 rpm" in said) == sending
    assert ("a real run would show live readings" in said and "hold the pump at about 3000 rpm" in said) != sending
    assert "page left out: CPU temperature unavailable" in said


@pytest.mark.parametrize("argv", [SERVE, RUN])
def test_no_lcd_reads_nothing_and_sends_nothing(command, argv, capsys):
    transport, sensors = command(*argv, "--no-lcd")
    assert blocks(transport) == []
    assert sensors is None or sensors.started == 0
    assert "pump screen" not in capsys.readouterr().out


def test_the_usb_screens_share_the_one_reader(command, monkeypatch):
    pytest.importorskip("PIL")
    from podle import cli
    from podle.outputs import tl_lcd

    seen = []
    real = tl_lcd.ScreenManager
    monkeypatch.setattr(tl_lcd, "ScreenManager", lambda *a, **kw: seen.append(kw["sensors"]) or real(*a, **kw))
    command(*SERVE, "--screens")
    assert seen == FakeSensors.made and len(seen) == 1
    assert cli.Sensors is FakeSensors
