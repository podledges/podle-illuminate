"""The pump's LCD block (``0x12 0x21``) and its single owner, ``AioComposer``. Nothing touches USB.

The block sets the pump speed as well as the screen, so these tests pin its bytes for the three
pump codes a managed pump may use, and check that every path refuses a slow code or a second writer.
"""

from dataclasses import replace

import pytest

from podle.config import load_devices, load_profile
from podle.outputs.wireless import WirelessOutput
from podle.wireless import aio, packets
from podle.wireless.aio import (
    MANAGED_PUMP_CODES,
    MAX_SAFE_PUMP_CODE,
    AioComposer,
    AioRoute,
    AioSettings,
    PumpConflict,
    aio_param,
    check_pump_code,
    pump_code_of,
)
from podle.wireless.transport import DryRunTransport, check_effect_packet

from conftest import stub_encode
from test_wireless_output import Clock, fake_registry

PUMP_MAC = packets.parse_mac("12:0e:e4:e5:66:e1")
MASTER_MAC = packets.parse_mac("d6:13:7e:72:ab:3c")
ROUTE = AioRoute(PUMP_MAC, MASTER_MAC, rx_type=8, channel=8)  # HS II S1 on this PC: rx 8, channel 8
SAKURA = AioSettings(label_rgb=(0xFF, 0x9E, 0xD8), value_rgb=(0xFF, 0xF1, 0xE6), unit_rgb=(0x5C, 0xE1, 0xE6))
READINGS = dict(cpu_temp=41, cpu_load=12, gpu_temp=38, gpu_load=7)


@pytest.fixture(autouse=True)
def no_leftover_owner():
    yield
    aio._managed.clear()


def golden(code_hi: int, code_lo: int) -> bytes:
    """The 240-byte RF payload, written out field by field from data/hydroshift-lcd/report.md."""
    param = bytes(
        [41, 12, 38, 7]  # 0-3: CPU temp, CPU load, GPU temp, GPU load
        + [0x00, 0x00]  # 4-5: fan rpm, big-endian
        + [2]  # 6: seconds per page
        + [1, 1, 1, 1, 1, 0]  # 7-12: show pump temp, CPU temp, CPU load, GPU temp, GPU load, fan rpm
        + [0xFF, 0xFF, 0x9E, 0xD8]  # 13-16: label ARGB, blush pink
        + [0xFF, 0xFF, 0xF1, 0xE6]  # 17-20: value ARGB, warm white
        + [0xFF, 0x5C, 0xE1, 0xE6]  # 21-24: unit ARGB, ice cyan
        + [100, 1, 0]  # 25-27: brightness, 1, design
        + [code_hi, code_lo]  # 28-29: pump code, big-endian (RF bytes 46-47)
        + [0, 0]  # 30-31: rotation, 0
    )
    head = bytes([0x12, 0x21]) + PUMP_MAC + MASTER_MAC + bytes([8, 8, 0, 0])  # rx, channel, 16-17 zero
    return head + param + bytes(240 - 18 - 32)


# --- byte goldens ---------------------------------------------------------------------------


@pytest.mark.parametrize("code, hi, lo", [(0, 0x00, 0x00), (45, 0x00, 0x2D), (90, 0x00, 0x5A)])
def test_profile_block_is_byte_exact_for_each_fast_pump_code(code, hi, lo):
    block = AioComposer(PUMP_MAC).compose(
        replace(SAKURA, pump_code=code), ROUTE, **READINGS
    )
    assert block.payload == golden(hi, lo)
    assert block.payload[46:48] == bytes([hi, lo]) and pump_code_of(block.payload) == code
    assert block.pump_code == code and block.source == "profile"


@pytest.mark.parametrize("code, hi, lo", [(0, 0x00, 0x00), (45, 0x00, 0x2D), (90, 0x00, 0x5A)])
def test_managed_block_is_byte_exact_for_each_managed_pump_code(code, hi, lo):
    c = AioComposer(PUMP_MAC)
    c.manage_pump("cooling")
    c.request_pump(code, "cooling")
    block = c.compose(SAKURA, ROUTE, **READINGS)
    assert block.payload == golden(hi, lo)
    assert block.source == "managed:cooling"


def test_block_goes_out_as_four_framed_usb_packets_the_guard_accepts():
    c = AioComposer(PUMP_MAC)
    c.manage_pump("cooling")
    block = c.compose(SAKURA, ROUTE, **READINGS)
    usb = block.usb_packets()
    assert [p[:4] for p in usb] == [bytes([0x10, seq, 8, 8]) for seq in range(4)]
    assert b"".join(p[4:] for p in usb) == golden(0, 0)
    for p in usb:
        check_effect_packet(p)


def test_profile_without_pump_code_keeps_the_old_default_of_90():
    block = AioComposer(PUMP_MAC).compose(SAKURA, ROUTE, **READINGS)
    assert block.payload == golden(0x00, 0x5A)


def test_managed_pump_without_lcd_settings_shows_the_preset_at_full_speed():
    c = AioComposer(PUMP_MAC)
    c.manage_pump("cooling")
    block = c.compose(None, ROUTE)
    assert block.pump_code == 0
    param = block.payload[18:50]
    assert param[25:28] == bytes([100, 1, 0]) and param[13:25] == bytes([255] * 12)  # design 0, white, 100


# --- codes above MAX_SAFE_PUMP_CODE, on every path ------------------------------------------


SLOW = [MAX_SAFE_PUMP_CODE + 1, 358, 1590, 0xFFFF]


@pytest.mark.parametrize("code", SLOW)
def test_slow_codes_are_refused_by_settings(code):
    with pytest.raises(ValueError, match="fast speeds only"):
        AioSettings(pump_code=code)


@pytest.mark.parametrize("code", SLOW + [-1])
def test_slow_codes_are_refused_by_the_param_builder(code):
    with pytest.raises(ValueError):
        aio_param(SAKURA, code)


@pytest.mark.parametrize("code", SLOW + [MAX_SAFE_PUMP_CODE, 1, 89, 91])
def test_a_managed_owner_may_only_ask_for_0_45_or_90(code):
    c = AioComposer(PUMP_MAC)
    c.manage_pump("cooling")
    with pytest.raises(ValueError):
        c.request_pump(code, "cooling")
    assert c.compose(None, ROUTE).pump_code == 0  # the refused request changed nothing


@pytest.mark.parametrize("code", [True, 1.0, "0", None])
def test_a_pump_code_must_be_a_plain_integer(code):
    with pytest.raises(ValueError):
        check_pump_code(code)


@pytest.mark.parametrize("code", SLOW)
def test_slow_codes_are_refused_by_the_transport_even_when_hand_built(code):
    payload = bytearray(AioComposer(PUMP_MAC).compose(SAKURA, ROUTE).payload)
    payload[46], payload[47] = code >> 8, code & 0xFF
    with pytest.raises(PermissionError, match="pump code"):
        check_effect_packet(packets.usb_packets(bytes(payload), 8, 8)[0])


@pytest.mark.parametrize("code", SLOW)
def test_slow_codes_are_refused_by_the_wireless_output(code):
    with pytest.raises(ValueError, match="fast speeds only"):
        make_output(lcd={"pump_code": code})
    out = make_output()
    with pytest.raises(ValueError, match="fast speeds only"):
        out.prepare_retarget(out.theme, out._looper.render, out.params, lcd={"pump_code": code})
    with pytest.raises(ValueError, match="fast speeds only"):
        out.update_render(out.theme, out._looper.render, out.params, lcd={"pump_code": code})
    assert out.lcd.pump_code == 90  # the profile's own setting is untouched


def test_managed_codes_are_the_documented_fast_ones_and_pass_the_transport():
    # Oracle: data/hydroshift-lcd/report.md - H2S codes 0, 45, 90 are 3200, 3100, 3000 rpm.
    assert MANAGED_PUMP_CODES == (0, 45, 90)
    assert MAX_SAFE_PUMP_CODE == 330
    for code in MANAGED_PUMP_CODES:
        c = AioComposer(PUMP_MAC)
        c.manage_pump("cooling")
        c.request_pump(code, "cooling")
        block = c.compose(None, ROUTE)
        assert block.pump_code == code
        check_effect_packet(block.usb_packets()[0])
        c.release()


# --- conflicting writers, on every path -----------------------------------------------------


def test_a_second_owner_is_refused():
    c = AioComposer(PUMP_MAC)
    c.manage_pump("cooling")
    c.manage_pump("cooling")  # the same owner again is a no-op
    with pytest.raises(PumpConflict, match="already managed by 'cooling'"):
        c.manage_pump("lcd-ui")
    with pytest.raises(PumpConflict, match="does not manage"):
        c.request_pump(45, "lcd-ui")


def test_a_second_composer_for_the_same_pump_is_refused():
    first = AioComposer(PUMP_MAC)
    first.manage_pump("cooling")
    second = AioComposer(PUMP_MAC)
    with pytest.raises(PumpConflict, match="elsewhere"):
        second.manage_pump("other")
    with pytest.raises(PumpConflict, match="elsewhere"):
        second.compose(SAKURA, ROUTE)  # nor can it send a profile's pump code meanwhile
    first.release()
    assert second.compose(SAKURA, ROUTE).pump_code == 90


def test_a_released_composer_cannot_write_beside_the_new_owner():
    first = AioComposer(PUMP_MAC)
    first.manage_pump("cooling")
    first.release()
    second = AioComposer(PUMP_MAC)
    second.manage_pump("other")
    with pytest.raises(PumpConflict, match="elsewhere"):
        first.compose(SAKURA, ROUTE)
    with pytest.raises(ValueError, match="nothing to compose"):
        first.compose(None, ROUTE)
    with pytest.raises(PumpConflict, match="does not manage"):
        first.request_pump(45, "cooling")
    with pytest.raises(PumpConflict, match="elsewhere"):
        first.manage_pump("cooling")


def test_check_display_refuses_a_pump_managed_elsewhere():
    AioComposer(PUMP_MAC).manage_pump("cooling")
    with pytest.raises(PumpConflict, match="elsewhere"):
        AioComposer(PUMP_MAC).check_display(SAKURA)


def test_request_without_management_is_refused():
    with pytest.raises(PumpConflict, match="does not manage"):
        AioComposer(PUMP_MAC).request_pump(0, "cooling")


def test_a_display_naming_its_own_pump_code_conflicts_with_a_managed_pump():
    c = AioComposer(PUMP_MAC)
    c.manage_pump("cooling")
    with pytest.raises(PumpConflict, match="pump_code 90 conflicts"):
        c.compose(AioSettings(pump_code=90), ROUTE)


def test_leave_pump_refuses_management_and_any_block():
    c = AioComposer(PUMP_MAC, leave_pump=True)
    with pytest.raises(PumpConflict, match="--no-lcd"):
        c.manage_pump("cooling")
    with pytest.raises(PumpConflict, match="--no-lcd"):
        c.compose(SAKURA, ROUTE)


def test_a_route_for_another_device_is_refused():
    other = AioRoute(packets.parse_mac("4c:48:ef:72:ab:e1"), MASTER_MAC, 4, 8)
    with pytest.raises(PumpConflict, match="not this composer's pump"):
        AioComposer(PUMP_MAC).compose(SAKURA, other)


def test_nothing_to_compose_without_settings_or_owner():
    with pytest.raises(ValueError, match="nothing to compose"):
        AioComposer(PUMP_MAC).compose(None, ROUTE)


# --- the wireless output: every LCD path goes through the one composer ----------------------


def make_output(lcd="profile", leave_pump=False, targets=None):
    devices = load_devices()
    prof = load_profile("sakura-hydroshift")
    t = DryRunTransport()
    out = WirelessOutput(
        devices, None, lambda *a: None, {},
        targets=targets or prof.wireless.get("targets"),
        lcd=prof.lcd if lcd == "profile" else lcd,
        leave_pump=leave_pump,
        rf_devices=fake_registry(devices), transport_factory=lambda: t, clock=Clock(), settle_s=0.0,
    )
    out._upload_device = lambda *a: None
    out._render_loop_for = lambda *a: (0.1, {}, 0.0)
    stub_encode(out)
    out.test_transport = t
    return out


def attach(out):
    """The dry-run transport, without the worker thread: queued jobs stay put until the test writes them."""
    out.test_transport.open()
    out._transport = out.test_transport


def sent_codes(t):
    return [pump_code_of(b"".join(bytes(p[4:]) for p in list(t.packets)[i : i + 4]))
            for i in range(0, len(t.packets), 4) if t.packets[i][5] == 0x21]


def lcd_packets(t):
    return [p for p in t.packets if p[1] == 0 and p[5] == 0x21]


def test_no_lcd_run_refuses_lcd_settings_and_managed_cooling():
    with pytest.raises(PumpConflict, match="--no-lcd"):
        make_output(leave_pump=True)
    out = make_output(lcd=None, leave_pump=True)
    with pytest.raises(PumpConflict, match="--no-lcd"):
        out.manage_pump("cooling")
    with pytest.raises(PumpConflict, match="--no-lcd"):
        out.update_render(None, lambda *a: None, {}, lcd={"design": 1})
    with pytest.raises(PumpConflict, match="--no-lcd"):
        out.prepare_retarget(None, lambda *a: None, {}, lcd={"design": 1})
    attach(out)
    out.send({})
    assert not out._jobs.get("lcd")
    out.upload_current()
    assert not lcd_packets(out.test_transport)  # the pump speed really was left alone


def test_managing_is_refused_while_the_profile_sets_the_pump_code():
    out = make_output()
    with pytest.raises(PumpConflict, match="pump_code 90 already sets"):
        out.manage_pump("cooling")


def test_profile_pump_code_cannot_arrive_after_management():
    out = make_output(lcd={"design": 2})
    out.manage_pump("cooling")
    for path in (
        lambda: out.update_render(None, lambda *a: None, {}, lcd={"design": 2, "pump_code": 90}),
        lambda: out.prepare_retarget(None, lambda *a: None, {}, lcd={"pump_code": 0}),
    ):
        with pytest.raises(PumpConflict, match="conflicts with the managed pump"):
            path()
    assert out.lcd.pump_code is None


def test_retarget_that_drops_a_managed_pump_is_refused():
    out = make_output(lcd=None, targets=["pump", "strimer"])
    out.manage_pump("cooling")
    with pytest.raises(PumpConflict, match="keep the pump targeted"):
        out.prepare_retarget(None, lambda *a: None, {}, targets=["strimer"], release=frozenset({"HS II S1"}))


def test_a_refused_update_render_changes_nothing():
    out = make_output(lcd={"design": 2})
    out.manage_pump("cooling")
    theme, params, render = out.theme, out.params, out._looper.render
    with pytest.raises(PumpConflict, match="conflicts with the managed pump"):
        out.update_render("other", lambda *a: None, {"x": 1}, lcd={"pump_code": 90})
    assert (out.theme, out.params, out._looper.render) == (theme, params, render)


def test_retarget_that_drops_a_managed_pump_is_refused_even_while_it_is_unavailable():
    out = make_output(lcd=None, targets=["pump", "strimer"])
    out.manage_pump("cooling")
    gone = {"HS II S1": "not bound in L-Connect"}
    with pytest.raises(PumpConflict, match="keep the pump targeted"):
        out.prepare_retarget(None, lambda *a: None, {}, targets=["strimer"], unavailable=gone)


def test_lcd_conflicts_are_refused_while_the_targeted_pump_is_unavailable():
    out = make_output(lcd=None, targets=["pump", "strimer"])
    out.manage_pump("cooling")
    gone = {"HS II S1": "not bound in L-Connect"}
    with pytest.raises(PumpConflict, match="conflicts with the managed pump"):
        out.prepare_retarget(None, lambda *a: None, {}, lcd={"pump_code": 90}, unavailable=gone)
    with pytest.raises(ValueError, match="fast speeds only"):
        out.prepare_retarget(None, lambda *a: None, {}, lcd={"pump_code": 900}, unavailable=gone)
    plan = out.prepare_retarget(None, lambda *a: None, {}, lcd={"design": 2}, unavailable=gone)
    assert plan.pump is None and plan.lcd is None


def test_a_second_output_cannot_manage_the_same_pump():
    first, second = make_output(lcd=None), make_output(lcd=None)
    first.manage_pump("cooling")
    with pytest.raises(PumpConflict, match="elsewhere"):
        second.manage_pump("cooling-2")
    first.close()  # closing releases the claim
    second.manage_pump("cooling-2")


def test_managed_pump_gets_its_block_on_every_path_without_lcd_settings():
    out = make_output(lcd=None)
    out.manage_pump("cooling")
    attach(out)
    out.upload_current()  # startup / confirmed switch
    plan = out.prepare_retarget(None, lambda *a: None, {})
    out.upload_retarget(plan, out.render_retarget(plan, {}))  # profile switch / refresh
    out._clock.t = 10.0
    out.send({})  # periodic, queued for the worker
    job = out._jobs.pop("lcd")
    out._write_lcd(out.rf, job[1])
    assert sent_codes(out.test_transport) == [0, 0, 0]


def test_the_block_is_composed_at_dispatch_with_the_latest_request():
    """A request made while an LCD job waits in the queue is what goes out, never the older code."""
    out = make_output(lcd={"design": 3})
    out.manage_pump("cooling")
    out.request_pump(90, "cooling")
    attach(out)
    out.send({})
    job = out._jobs.pop("lcd")  # queued while the request was 90
    out.request_pump(0, "cooling")  # e.g. a fault demands full speed
    out._write_lcd(out.rf, job[1])
    assert sent_codes(out.test_transport) == [0]


def test_profile_pump_code_still_goes_out_unmanaged():
    out = make_output()
    attach(out)
    out.upload_current()
    assert sent_codes(out.test_transport) == [90]


def test_simultaneous_h2s_media_never_alters_rf_blocks_or_pump_speed(tmp_path):
    """Running H2S USB media (play, stop, error) beside WirelessOutput leaves every RF 0x12 0x21 byte identical."""
    import io
    from PIL import Image
    from podle.config import Screen
    from podle.outputs.h2s_lcd import DryRunH2STransport
    from podle.outputs.tl_lcd import ScreenManager
    from podle.screens.library import ScreenLibrary

    def run_sequence(with_media: bool) -> list[bytes]:
        out = make_output(lcd={"design": 3})
        out.manage_pump("cooling")
        attach(out)
        mgr = None
        if with_media:
            lib = ScreenLibrary(tmp_path / "lib")
            buf = io.BytesIO()
            Image.new("RGB", (480, 480), (255, 158, 216)).save(buf, "PNG")
            pic = lib.add(buf.getvalue(), "sakura.png")
            cooler = Screen("H2S-120EE4E566E1", "CPU cooler", index=1, kind="h2s", usb_serial="PIN1")
            mgr = ScreenManager([cooler], send=False, h2s_transport_factory=DryRunH2STransport, library=lib)
            mgr.start()
            mgr.play(cooler.serial, pic["id"])
            assert mgr.workers[cooler.serial].wait_idle(5.0)
        try:
            out.upload_current()
            out.request_pump(45, "cooling")
            plan = out.prepare_retarget(None, lambda *a: None, {}, lcd={"design": 5})
            out.upload_retarget(plan, out.render_retarget(plan, {}))
            if mgr is not None:
                mgr.set_mode("off", ["H2S-120EE4E566E1"])
            out.request_pump(0, "cooling")
            out._clock.t = 10.0
            out.send({})
            job = out._jobs.pop("lcd")
            out._write_lcd(out.rf, job[1])
            return [bytes(p) for p in out.test_transport.packets]
        finally:
            if mgr is not None:
                mgr.close()
            out.close()

    baseline = run_sequence(with_media=False)
    with_h2s = run_sequence(with_media=True)
    assert with_h2s == baseline
    assert sent_codes(type("T", (), {"packets": with_h2s})()) == [0, 45, 0]
    # Guard still rejects > MAX_SAFE_PUMP_CODE (331)
    with pytest.raises(ValueError, match="fast speeds only"):
        check_pump_code(MAX_SAFE_PUMP_CODE + 1)
