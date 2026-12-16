"""Transport guards and dry-run. Nothing here opens USB."""

import zlib

import numpy as np
import pytest

from podle.config import list_profiles, load_devices
from podle.loop import LoopBuffer
from podle.signals.analysis import BPM_MAX, BPM_MIN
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


def test_usb_transport_opens_once_lconnect_is_gone(monkeypatch):
    """The L-Connect probe is a gate, not a wall: with none running, `open` goes on to the dongle."""
    import podle.wireless.transport as tr

    monkeypatch.setattr(tr, "running_lconnect_processes", list)
    monkeypatch.setattr(UsbTransport, "list_senders", classmethod(lambda cls, *a: []))
    with pytest.raises(RuntimeError, match="no RF sender dongle found"):
        UsbTransport().open()


def test_check_dongle_refuses_when_nothing_is_attached(monkeypatch, capsys):
    """`scripts/lights.ps1` gates its L-Connect handoff on this exit code, so it must be 1 here."""
    from podle.cli import main

    monkeypatch.setattr(UsbTransport, "list_senders", classmethod(lambda cls, *a, **k: []))
    assert main(["check-dongle"]) == 1
    assert "no RF sender dongle found" in capsys.readouterr().err


def test_check_dongle_answers_while_lconnect_still_owns_the_dongle(monkeypatch, capsys):
    """The probe exists to run *before* the handoff, so L-Connect running must not change it.

    Enumerating senders claims nothing. A probe that opened the dongle instead would refuse here
    with "L-Connect is running", and `lights.ps1` would bounce L-Connect for every single run.
    """
    import podle.wireless.transport as tr
    from podle.cli import main

    monkeypatch.setattr(tr, "running_lconnect_processes", lambda: ["L-Connect 3"])
    monkeypatch.setattr(UsbTransport, "list_senders", classmethod(lambda cls, *a, **k: [object()]))
    monkeypatch.setattr(
        UsbTransport, "open", lambda self: pytest.fail("the probe must not claim the dongle")
    )
    assert main(["check-dongle"]) == 0
    assert "RF sender dongle found" in capsys.readouterr().out


def test_check_dongle_accepts_a_second_dongle_because_the_run_would(monkeypatch, capsys):
    """The gate must answer the question the run actually asks, and the run asks `for_master`.

    Every CLI path that sends builds its transport through `UsbTransport.for_master`, which
    opens each sender by explicit index and keeps the one reporting the profile's master MAC -
    so two attached dongles is a working setup. Refusing it here would stop `lights.ps1` before
    a run that would have driven the lights perfectly well.
    """
    from podle.cli import main

    monkeypatch.setattr(
        UsbTransport, "list_senders", classmethod(lambda cls, *a, **k: [object(), object()])
    )
    assert main(["check-dongle"]) == 0
    assert "RF sender dongle found (2)" in capsys.readouterr().out


def test_usb_transport_write_requires_open():
    with pytest.raises(RuntimeError):
        UsbTransport().write(bytes([0x10, 1, 8, 1]) + bytes(60))


PROXY_BUDGET = int(packets.MAX_COMPRESSED_LEN * 0.9)  # 10% margin, since zlib is not the device codec


def profile_loop(slug, bpm=None):
    """A profile's loop as WirelessOutput would upload it: its own [wireless] geometry, the theme alone.

    `bpm=None` is the free-running loop, 0.1 s per frame on one fixed signal snapshot. A number is
    the tempo loop the output uploads instead once audio has a confident beat: the interval becomes
    `beats * 60 / bpm / frames` and `FakeAudio(bpm)` drives the theme frame by frame. That second
    loop is the busier of the two - every frame sits at a different point in the bar, so it
    compresses worse - and it is the one most of the case actually plays while music is on.

    `[[reaction]]` blocks compose on top of the theme and are not covered here.
    """
    from podle.config import load_profile
    from podle.loop import fit_to_loop
    from podle.signals.fake_audio import FakeAudio
    from podle.themes import build_params, load_theme

    devices = load_devices()
    prof = load_profile(slug)
    theme = load_theme(prof.theme)
    beats = int(prof.wireless.get("beats", 8))
    frames = beats * int(prof.wireless.get("frames_per_beat", 6))
    interval = 0.1 if bpm is None else beats * 60.0 / bpm / frames
    buf = LoopBuffer(devices, frames=frames, interval=interval)
    params = fit_to_loop(theme, build_params(theme, devices, prof.palette, prof.params), buf.period)
    if bpm is None:
        return frames, buf.render(theme, params)
    fake = FakeAudio(bpm)
    return frames, buf.render(theme, params, signals_at=lambda t: dict(fake.at(t)))


# Free-running, then both ends and the middle of the tempo range the audio signal can report.
TEMPOS = [None, BPM_MIN, 0.5 * (BPM_MIN + BPM_MAX), BPM_MAX]
TEMPO_IDS = ["free"] + [f"bpm{b:g}" for b in TEMPOS[1:]]


@pytest.mark.skipif(not yuz.available(), reason="yuz.dll not installed")
@pytest.mark.parametrize("bpm", TEMPOS, ids=TEMPO_IDS)
@pytest.mark.parametrize("slug", list_profiles())
def test_profile_loop_fits_device_cap(slug, bpm):
    """Every checked-in profile must reach every device, at any tempo it can be asked to run at.

    The authoritative check: L-Connect's own codec, so it needs yuz.dll (Windows).
    `fit_loop` may buy the fit with colour depth, so this asserts a profile is uploadable at all,
    not that it keeps full depth; `test_profile_loop_keeps_full_colour_depth` is the softer check.
    """
    from podle.wireless.effect import fit_loop

    frames, data = profile_loop(slug, bpm)
    for name, arr in data.items():
        assert (arr & 0b11 == 0).all(), name  # quantised to 6 bits
        try:
            fit_loop(arr)
        except ValueError as e:
            pytest.fail(f"{slug} on {name} ({frames} frames x {arr.shape[1]} LEDs): {e}")


@pytest.mark.skipif(not yuz.available(), reason="yuz.dll not installed")
@pytest.mark.parametrize("bpm", TEMPOS, ids=TEMPO_IDS)
@pytest.mark.parametrize("slug", list_profiles())
def test_profile_loop_colour_depth_on_every_device(slug, bpm):
    """What each profile costs in colour depth, recorded rather than enforced.

    Only the 174-LED GPU Strimer is tight enough to lose depth today, and only for the two busiest
    themes. The floor is what matters: a loop that needs below MIN_QUANTIZE_BITS does not go out at
    all, and the test above is the one that fails then.
    """
    from podle.wireless.effect import MIN_QUANTIZE_BITS, fit_loop

    _, data = profile_loop(slug, bpm)
    for name, arr in data.items():
        _, bits = fit_loop(arr)
        assert bits >= MIN_QUANTIZE_BITS, name


@pytest.mark.parametrize("bpm", TEMPOS, ids=TEMPO_IDS)
@pytest.mark.parametrize("slug", list_profiles())
def test_profile_loop_stays_within_proxy_size_budget(slug, bpm):
    """A size budget that runs without yuz.dll, so that loop cannot grow out of range unnoticed.

    Measured at MIN_QUANTIZE_BITS, the depth `fit_loop` falls back to: that is the one size a
    profile cannot talk its way out of, and the busiest profile today sits at about 60% of this
    budget there (neon-runner's 174-LED GPU strimer on a tempo loop).
    zlib is a different codec, so this does not prove the device cap - only
    test_profile_loop_fits_device_cap does.
    """
    from podle.wireless.effect import MIN_QUANTIZE_BITS, quantize_

    frames, data = profile_loop(slug, bpm)
    for name, arr in data.items():
        floor = np.ascontiguousarray(quantize_(arr, MIN_QUANTIZE_BITS)).tobytes()
        size = len(zlib.compress(floor, 9))
        assert size <= PROXY_BUDGET, f"{slug} on {name} ({frames} frames x {arr.shape[1]} LEDs): {size} B"
