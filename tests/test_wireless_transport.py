"""Transport guards and dry-run. Nothing here opens USB."""

import numpy as np
import pytest

from podle.config import list_profiles, load_devices
from podle.loop import LoopBuffer
from podle.wireless import packets, yuz
from podle.wireless.transport import DryRunTransport, UsbTransport, check_effect_packet, execute


def plan(n=500):
    h = packets.EffectHeader(
        device_mac=packets.parse_mac("12:0e:e4:e5:66:e1"),
        master_mac=packets.parse_mac("d6:13:7e:72:ab:3c"),
        effect_index=bytes(4),
        total_frame=30,
        led_num=24,
        interval_ms=54,
    )
    return packets.upload_plan(h, b"\x01" * n, channel=8, rx_type=1)


def test_dry_run_records_every_packet_and_sleeps_nothing():
    p = plan()
    t = DryRunTransport()
    t.open()
    slept = []
    execute(p, t, sleep=slept.append)
    assert len(t.packets) == p.packet_count
    assert sum(slept) == pytest.approx(p.min_duration_s)


def test_dry_run_requires_open():
    with pytest.raises(RuntimeError):
        DryRunTransport().write(bytes(64))


@pytest.mark.parametrize("pkt, err", [
    (bytes(63), ValueError),
    (bytes([0x16]) + bytes(63), PermissionError),  # CloseSenderUsb-style command
    (bytes([0x10, 0, 8, 1, 0x12, 0x23]) + bytes(58), PermissionError),  # close-wifi command
    (bytes([0x10, 0, 8, 1, 0x12, 0x15]) + bytes(58), PermissionError),  # SaveConfig broadcast
    (bytes([0x10, 4, 8, 1]) + bytes(60), ValueError),
])
def test_guard_rejects_non_effect_packets(pkt, err):
    with pytest.raises(err):
        check_effect_packet(pkt)


def test_usb_transport_refuses_while_lconnect_runs(monkeypatch):
    import podle.wireless.transport as tr

    monkeypatch.setattr(tr, "running_lconnect_processes", lambda: ["L-Connect-Service"])
    monkeypatch.setattr(UsbTransport, "list_senders", classmethod(lambda cls, *a: pytest.fail("must not touch USB")))
    with pytest.raises(RuntimeError, match="L-Connect is running"):
        UsbTransport().open()


def test_usb_transport_write_requires_open():
    with pytest.raises(RuntimeError):
        UsbTransport().write(bytes([0x10, 1, 8, 1]) + bytes(60))


@pytest.mark.skipif(not yuz.available(), reason="yuz.dll not installed")
@pytest.mark.parametrize("slug", list_profiles())
def test_profile_loop_fits_device_cap(slug):
    """Every checked-in profile's real uploaded loop must fit the devices' 12288-byte cap.

    Geometry is the profile's own [wireless] block, rendered free-running at 0.1 s per frame -
    what WirelessOutput uploads when no tempo is detected, and the longest span a loop can cover.
    """
    from podle.config import load_profile
    from podle.loop import fit_to_loop
    from podle.themes import build_params, load_theme
    from podle.wireless.effect import compress_loop

    devices = load_devices()
    prof = load_profile(slug)
    theme = load_theme(prof.theme)
    frames = int(prof.wireless.get("beats", 8)) * int(prof.wireless.get("frames_per_beat", 6))
    buf = LoopBuffer(devices, frames=frames, interval=0.1)
    params = fit_to_loop(theme, build_params(theme, devices, prof.palette, prof.params), buf.period)
    data = buf.render(theme, params)
    for name, arr in data.items():
        assert (arr & 0b11 == 0).all(), name  # quantised to 6 bits
        try:
            compress_loop(arr)
        except ValueError as e:
            pytest.fail(f"{slug} on {name} ({frames} frames x {arr.shape[1]} LEDs): {e}")
