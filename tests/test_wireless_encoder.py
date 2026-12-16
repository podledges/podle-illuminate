"""Offline tests for the wireless effect encoder. No USB I/O."""

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from podle.wireless import packets, yuz
from podle.wireless.effect import (
    MIN_QUANTIZE_BITS,
    QUANTIZE_BITS,
    compress_loop,
    fit_loop,
    from_loop,
    load_effect_file,
    quantize_,
)

ROOT = Path(__file__).resolve().parents[1]
SAVED = sorted((ROOT / "tests" / "fixtures" / "effects").glob("*.effect"))  # captured from L-Connect 2026-10-29

needs_yuz = pytest.mark.skipif(not yuz.available(), reason="yuz.dll not installed")
MASTER = "d6:13:7e:72:ab:3c"


def sakura_loop(frames: int, leds: int) -> np.ndarray:
    """Slow warm-white <-> blush-pink wave, ~60% brightness."""
    white = np.array([255, 241, 230], dtype=np.float32)
    pink = np.array([255, 158, 216], dtype=np.float32)
    t = np.arange(frames)[:, None] / frames
    x = np.arange(leds)[None, :] / leds
    mix = (0.5 + 0.5 * np.sin(2 * np.pi * (t + x)))[..., None]
    return ((white * (1 - mix) + pink * mix) * 0.6).astype(np.uint8)


# --- yuz ---------------------------------------------------------------------

@needs_yuz
@pytest.mark.parametrize("data", [
    bytes(3000),
    bytes(range(256)) * 20,
    np.random.default_rng(1).integers(0, 256, 5000, dtype=np.uint8).tobytes(),
])
def test_yuz_roundtrip(data):
    assert yuz.decode(yuz.encode(data), len(data)) == data


@needs_yuz
@pytest.mark.skipif(not SAVED, reason="no .effect fixtures")
@pytest.mark.parametrize("path", SAVED, ids=lambda p: p.stem)
def test_saved_effect_reencodes_byte_identical(path):
    eff = load_effect_file(path)
    frames = eff.frames()
    assert frames.shape == (eff.total_frame, eff.led_num, 3)
    assert compress_loop(frames) == eff.compressed


# --- effect ------------------------------------------------------------------

@needs_yuz
def test_full_precision_long_loop_exceeds_limit_on_gpu_strimer():
    # Documents the constraint: 300 smooth 8-bit frames x 174 LEDs is ~13 KB.
    with pytest.raises(ValueError, match="limit"):
        compress_loop(sakura_loop(300, 174))


@needs_yuz
def test_quantized_sakura_loop_fits_device_limit():
    loop = quantize_(sakura_loop(300, 174))  # biggest device: GPU strimer
    eff = from_loop(loop, 54, packets.new_effect_index())
    assert len(eff.compressed) <= packets.MAX_COMPRESSED_LEN
    assert np.array_equal(eff.frames(), loop)


def test_quantize_in_place():
    loop = np.full((2, 3, 3), 0xFF, np.uint8)
    assert quantize_(loop, 6) is loop
    assert (loop == 0xFC).all()


@needs_yuz
def test_noise_loop_rejected_over_limit():
    noise = np.random.default_rng(2).integers(0, 256, (300, 174, 3), dtype=np.uint8)
    with pytest.raises(ValueError, match="limit"):
        compress_loop(noise)


def test_compress_loop_rejects_bad_shape():
    with pytest.raises(ValueError):
        compress_loop(np.zeros((10, 5), np.uint8))


# --- fit_loop ----------------------------------------------------------------

@needs_yuz
def test_fit_loop_keeps_full_depth_when_the_loop_already_fits():
    loop = sakura_loop(300, 52)
    data, bits = fit_loop(loop)
    assert bits == QUANTIZE_BITS
    assert len(data) <= packets.MAX_COMPRESSED_LEN


@needs_yuz
def test_fit_loop_trades_colour_depth_for_size_and_says_so():
    """Depth is the only thing it may give up: the frames, their order and the seam stay as rendered."""
    loop = sakura_loop(300, 174)  # biggest device: GPU strimer
    with pytest.raises(ValueError, match="limit"):
        compress_loop(loop.copy())  # 8-bit does not fit there

    raw = loop.copy()
    data, bits = fit_loop(loop, bits=8)
    assert 8 > bits >= MIN_QUANTIZE_BITS
    assert len(yuz.encode(quantize_(raw.copy(), bits).tobytes())) <= packets.MAX_COMPRESSED_LEN
    assert len(yuz.encode(quantize_(raw.copy(), bits + 1).tobytes())) > packets.MAX_COMPRESSED_LEN, (
        "it stops at the highest depth that fits, not below it"
    )
    assert len(data) <= packets.MAX_COMPRESSED_LEN
    assert (loop & ((1 << (8 - bits)) - 1) == 0).all(), "quantised in place to the depth it reports"
    assert loop.shape == (300, 174, 3)
    assert yuz.decode(data, loop.size) == loop.tobytes(), "the bytes it returns are this loop"


@needs_yuz
def test_fit_loop_refuses_what_does_not_fit_even_at_the_lowest_depth():
    noise = np.random.default_rng(2).integers(0, 256, (300, 174, 3), dtype=np.uint8)
    with pytest.raises(ValueError, match=f"{MIN_QUANTIZE_BITS}-bit"):
        fit_loop(noise)


@pytest.mark.parametrize("bits,min_bits", [(4, 6), (6, 0), (9, 4)])
def test_fit_loop_rejects_a_bad_depth_range_without_touching_the_loop(bits, min_bits):
    loop = np.full((2, 4, 3), 0xFF, np.uint8)
    with pytest.raises(ValueError, match="min_bits"):
        fit_loop(loop, bits=bits, min_bits=min_bits)
    assert (loop == 0xFF).all()


@pytest.mark.parametrize(
    "loop",
    [np.zeros((4, 3), np.uint8), np.zeros((2, 4, 3), np.float32), np.zeros((2, 4, 4), np.uint8)],
    ids=["2d", "float", "four-channel"],
)
def test_fit_loop_rejects_a_malformed_loop(loop):
    with pytest.raises(ValueError, match="uint8"):
        fit_loop(loop)


# --- packets -----------------------------------------------------------------

def header(**kw):
    base = dict(
        device_mac=packets.parse_mac("4c:48:ef:72:ab:e1"),
        master_mac=packets.parse_mac(MASTER),
        effect_index=bytes.fromhex("01366263"),
        total_frame=300,
        led_num=174,
        interval_ms=54.25,
    )
    base.update(kw)
    return packets.EffectHeader(**base)


def test_header_layout():
    comp = bytes(range(250)) * 3  # 750 bytes -> 4 data payloads
    rf = packets.rf_payloads(header(), comp)
    assert len(rf) == 5 and all(len(p) == 240 for p in rf)
    h = rf[0]
    assert h[0:2] == b"\x12\x20"
    assert h[2:8] == bytes.fromhex("4c48ef72abe1")
    assert h[8:14] == bytes.fromhex("d6137e72ab3c")
    assert h[14:18] == bytes.fromhex("01366263")
    assert (h[18], h[19]) == (0, 5)
    assert int.from_bytes(h[20:24], "big") == 750
    assert int.from_bytes(h[25:27], "big") == 300
    assert h[27] == 174
    assert int.from_bytes(h[32:34], "big") == 54 and h[34] == 25
    assert h[28:32] == bytes(4)
    assert [p[18] for p in rf] == [0, 1, 2, 3, 4]


def test_reassemble_inverts_rf_payloads():
    comp = np.random.default_rng(3).integers(0, 256, 4321, dtype=np.uint8).tobytes()
    meta, data = packets.reassemble(packets.rf_payloads(header(), comp))
    assert data == comp
    assert meta["total_frame"] == 300 and meta["led_num"] == 174
    assert meta["interval_ms"] == pytest.approx(54.25)


def test_usb_split():
    rf = packets.rf_payloads(header(), b"\xaa" * 10)[1]
    usb = packets.usb_packets(rf, channel=8, rx_type=4)
    assert len(usb) == 4 and all(len(p) == 64 for p in usb)
    assert [p[:4] for p in usb] == [bytes([0x10, s, 8, 4]) for s in range(4)]
    assert b"".join(p[4:] for p in usb) == rf


def test_upload_plan_matches_lconnect_timing():
    plan = packets.upload_plan(header(), b"\x01" * 440, channel=8, rx_type=4)
    # header x4 + 2 data payloads, 4 USB packets each
    assert len(plan.steps) == 6
    assert plan.packet_count == 24
    assert plan.min_duration_s == pytest.approx(3 * 0.020 + 0.010)
    assert plan.steps[0].usb_packets == plan.steps[3].usb_packets


def test_size_cap_enforced():
    with pytest.raises(ValueError, match="limit"):
        packets.rf_payloads(header(), b"\x00" * (packets.MAX_COMPRESSED_LEN + 1))


def test_only_effect_packets_are_built():
    for p in packets.rf_payloads(header(device_mac=packets.BROADCAST_MAC), b"\x05" * 999):
        assert p[0:2] == b"\x12\x20"


def test_effect_index_is_ms_since_midnight():
    idx = packets.new_effect_index(datetime(2026, 10, 29, 1, 2, 3, 456000))
    assert int.from_bytes(idx, "big") == ((1 * 60 + 2) * 60 + 3) * 1000 + 456


@pytest.mark.parametrize("bad", ["aa:bb", "zz:00:00:00:00:00"])
def test_parse_mac_rejects_garbage(bad):
    with pytest.raises(ValueError):
        packets.parse_mac(bad)
