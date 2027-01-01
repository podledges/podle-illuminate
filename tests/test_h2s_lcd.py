"""Offline tests for HydroShift II LCD-S (USB 1cbe:a034) framing, transport, worker, and gates.

No real USB, RF, or HID device is ever opened. All hardware checks use fake USB objects and
in-memory cryptographic verification against the decompiled lcd207.WinUsbH2S protocol.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import threading
import time
import tracemalloc
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("PIL")

from PIL import Image, ImageDraw

from podle.config import (
    COOLER_SCREEN_LABEL,
    Device,
    Screen,
    h2s_logical_serial,
    h2s_usb_serial,
    load_devices,
    load_screens,
    media_screens,
    screen_image,
)
from podle.outputs import h2s_lcd, tl_lcd
from podle.outputs.h2s_lcd import DryRunH2STransport, H2SUsbTransport
from podle.outputs.tl_lcd import ScreenManager
from podle.screens import Refused, frame as tl_frame
from podle.screens.des import DesCbc
from podle.screens.h2s_frame import (
    CMD_PUSH_JPG,
    ENCRYPTED_HEADER_LEN,
    HEADER_BLOCK_LEN,
    MAX_JPEG,
    PLAIN_HEADER_LEN,
    SIZE,
    TRAILER,
    H2SFrameBuilder,
    check_h2s_frame,
    encrypt_h2s_header,
)
from podle.screens.library import ScreenLibrary
from podle.screens.phone import PhoneServer
from podle.screens.placement import Placement


def _make_jpeg(size: tuple[int, int] = (SIZE, SIZE), color=(92, 225, 230)) -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _quadrant_png(size: tuple[int, int] = (600, 600)) -> bytes:
    """Four-corner distinct colors so square vs circle crop and corner preservation are exact."""
    im = Image.new("RGB", size, (0, 0, 0))
    d = ImageDraw.Draw(im)
    w, h = size
    d.rectangle((0, 0, w // 2, h // 2), fill=(250, 20, 20))        # top-left red
    d.rectangle((w // 2, 0, w, h // 2), fill=(20, 250, 20))        # top-right green
    d.rectangle((0, h // 2, w // 2, h), fill=(20, 20, 250))        # bottom-left blue
    d.rectangle((w // 2, h // 2, w, h), fill=(250, 250, 20))       # bottom-right yellow
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _build_raw_header_frame(cmd: int, payload: bytes, clock_ms: int = 0x12345678) -> bytearray:
    plain = bytearray(PLAIN_HEADER_LEN)
    plain[0] = cmd
    plain[2:4] = tl_frame.MAGIC
    plain[4:8] = (clock_ms & 0xFFFFFFFF).to_bytes(4, "little")
    plain[8:12] = len(payload).to_bytes(4, "big")
    out = bytearray(HEADER_BLOCK_LEN + len(payload))
    encrypt_h2s_header(plain, memoryview(out)[:HEADER_BLOCK_LEN])
    out[HEADER_BLOCK_LEN:] = payload
    return out


# --- protocol & frame builder --------------------------------------------------------------------

def test_h2s_header_matches_dotnet_des_crosscheck_sha256():
    """Exact synthetic 500-byte plaintext cross-checked against .NET DES.Create() CBC/PKCS7."""
    plain = bytearray(PLAIN_HEADER_LEN)
    plain[0:12] = bytes.fromhex("65 00 1a 6d 78 56 34 12 00 01 02 03")
    envelope = bytearray(HEADER_BLOCK_LEN)
    encrypt_h2s_header(plain, memoryview(envelope))
    assert envelope[ENCRYPTED_HEADER_LEN : HEADER_BLOCK_LEN - 2] == bytes(6)
    assert envelope[HEADER_BLOCK_LEN - 2 : HEADER_BLOCK_LEN] == TRAILER
    assert (
        hashlib.sha256(bytes(envelope)).hexdigest()
        == "00a90d29524e20a86015f138a3278c6f9b54354b819491354703b5dcf9f8ca64"
    )


def test_h2s_builder_builds_exact_length_frames_and_handles_clock_wrap():
    builder = H2SFrameBuilder()
    big = _make_jpeg(color=(255, 158, 216))
    # Create a noisier larger JPEG followed by a smaller flat JPEG
    noisy = Image.effect_noise((SIZE, SIZE), 80).convert("RGB")
    buf = io.BytesIO()
    noisy.save(buf, "JPEG", quality=90)
    large_jpg = buf.getvalue()
    assert len(large_jpg) > len(big)

    f1 = builder.build(large_jpg, clock_ms=0x1_0000_0042)
    assert len(f1) == HEADER_BLOCK_LEN + len(large_jpg)
    check_h2s_frame(f1)
    # Check low 32 bits of clock wrapped cleanly
    head1 = DesCbc(tl_frame.KEY, tl_frame.KEY).decrypt_prefix(f1, 63)
    assert int.from_bytes(head1[4:8], "little") == 0x42
    assert int.from_bytes(head1[8:12], "big") == len(large_jpg)

    f2 = builder.build(big, clock_ms=0xFFFFFFFF)
    assert len(f2) == HEADER_BLOCK_LEN + len(big)
    check_h2s_frame(f2)


@pytest.mark.parametrize("cmd", [10, 11, 15, 40, 51, 52, 97, 98, 102, 121, 122, 123, 150, 250, 251, 252])
def test_non_media_commands_are_refused_before_usb(cmd):
    jpg = _make_jpeg()
    bad = _build_raw_header_frame(cmd, jpg)
    with pytest.raises(PermissionError):
        check_h2s_frame(bad)


def test_corrupt_envelope_padding_length_dimensions_and_cross_protocol_are_refused():
    builder = H2SFrameBuilder()
    jpg = _make_jpeg()
    good = bytearray(builder.build(jpg, clock_ms=5))

    # Corrupt trailer
    bad_trailer = bytearray(good)
    bad_trailer[510:512] = b"\x00\x00"
    with pytest.raises(PermissionError, match="trailer"):
        check_h2s_frame(bad_trailer)

    # Non-zero reserved envelope bytes (504..509)
    bad_res = bytearray(good)
    bad_res[505] = 1
    with pytest.raises(PermissionError, match="reserved"):
        check_h2s_frame(bad_res)

    # Trailing extra byte
    with pytest.raises(PermissionError, match="payload length"):
        check_h2s_frame(bytes(good) + b"\x00")

    # Truncated byte
    with pytest.raises(PermissionError, match="payload length"):
        check_h2s_frame(bytes(good)[:-1])

    # Empty / too small
    with pytest.raises(ValueError):
        check_h2s_frame(bytes(good)[:HEADER_BLOCK_LEN])

    # Oversized
    with pytest.raises(ValueError):
        check_h2s_frame(_build_raw_header_frame(CMD_PUSH_JPG, b"\xff\xd8\xff" + bytes(MAX_JPEG)))

    # Wrong JPEG dimensions (400x400 instead of 480x480)
    jpg_400 = _make_jpeg((400, 400))
    with pytest.raises(PermissionError, match="480x480"):
        check_h2s_frame(_build_raw_header_frame(CMD_PUSH_JPG, jpg_400))

    # Bad PKCS#7 padding in decrypted plaintext
    plain_bad_pad = bytearray(504)
    plain_bad_pad[0] = CMD_PUSH_JPG
    plain_bad_pad[2:4] = tl_frame.MAGIC
    plain_bad_pad[8:12] = len(jpg).to_bytes(4, "big")
    plain_bad_pad[500:504] = b"\x05\x05\x05\x05"  # wrong padding byte
    # Encrypt raw 63 blocks (encrypt_into would pad 8 more, so take first 504 bytes)
    raw_enc = DesCbc(tl_frame.KEY, tl_frame.KEY).encrypt(bytes(plain_bad_pad))[:504]
    bad_pad_frame = raw_enc + bytes(6) + TRAILER + jpg
    with pytest.raises(PermissionError):
        check_h2s_frame(bad_pad_frame)

    # Cross-protocol: TL frame refused by H2S, H2S frame refused by TL
    tl_bytes = bytes(tl_frame.FrameBuilder().build(jpg_400, clock_ms=1))
    with pytest.raises(PermissionError):
        check_h2s_frame(tl_bytes)
    with pytest.raises(ValueError):
        tl_frame.check_frame(good)


# --- USB transport (faked, zero real hardware) ---------------------------------------------------

class FakeEp:
    def __init__(self, addr: int):
        self.bEndpointAddress = addr


class FakeH2SUsbDev:
    def __init__(
        self,
        serial: str | None,
        *,
        endpoints: tuple[int, ...] = (h2s_lcd.EP_OUT, h2s_lcd.EP_IN),
        short_write: bool = False,
        reply: bytes | None = b"\x65" + bytes(511),
        read_error: Exception | None = None,
    ):
        self.serial_number = serial
        self._endpoints = [FakeEp(a) for a in endpoints]
        self._short_write = short_write
        self._reply = reply
        self._read_error = read_error
        self.writes: list[tuple[int, bytes, int]] = []
        self.reads: list[tuple[int, int, int]] = []

    def get_active_configuration(self):
        return {(0, 0): self._endpoints}

    def write(self, ep, data, timeout=0):
        raw = bytes(data)
        self.writes.append((ep, raw, timeout))
        return len(raw) - 1 if self._short_write else len(raw)

    def read(self, ep, size, timeout=0):
        self.reads.append((ep, size, timeout))
        if self._read_error is not None:
            raise self._read_error
        return self._reply


def _patch_usb(monkeypatch, devs):
    import usb.util

    disposed, claimed, released = [], [], []
    monkeypatch.setattr(h2s_lcd, "list_h2s", lambda: [(d.serial_number, d) for d in devs])
    monkeypatch.setattr(h2s_lcd, "_dispose", lambda d: disposed.append(d))
    monkeypatch.setattr(usb.util, "claim_interface", lambda d, i: claimed.append((d, i)))
    monkeypatch.setattr(usb.util, "release_interface", lambda d, i: released.append((d, i)))
    return disposed, claimed, released


def test_h2s_usb_transport_pins_serial_verifies_descriptors_and_fails_closed(monkeypatch):
    # Happy path
    dev = FakeH2SUsbDev("H2SPIN0001")
    other = FakeH2SUsbDev("H2SPIN9999")
    disposed, claimed, released = _patch_usb(monkeypatch, [other, dev])
    t = H2SUsbTransport("H2SPIN0001")
    t.open()
    assert claimed == [(dev, 0)] and disposed == [other]
    frame = H2SFrameBuilder().build(_make_jpeg(), clock_ms=10)
    t.write(frame)
    assert len(dev.writes) == 1 and dev.writes[0][0] == h2s_lcd.EP_OUT
    assert len(dev.reads) == 1 and dev.reads[0][0] == h2s_lcd.EP_IN
    # Non-media command refused before USB write
    with pytest.raises(PermissionError):
        t.write(_build_raw_header_frame(97, _make_jpeg()))
    assert len(dev.writes) == 1
    t.close()
    assert released == [(dev, 0)] and dev in disposed


def test_h2s_usb_transport_rejects_bad_endpoints_duplicates_missing_short_write_and_timeout(monkeypatch):
    # Duplicate serial
    a, b = FakeH2SUsbDev("DUP0001"), FakeH2SUsbDev("DUP0001")
    disposed, claimed, _ = _patch_usb(monkeypatch, [a, b])
    with pytest.raises(RuntimeError, match="refusing to guess"):
        H2SUsbTransport("DUP0001").open()
    assert disposed == [a, b] and claimed == []

    # Missing serial with busy unreadable device
    busy = FakeH2SUsbDev(None)
    disposed, claimed, _ = _patch_usb(monkeypatch, [busy])
    with pytest.raises(RuntimeError, match="not attached.*busy"):
        H2SUsbTransport("MISSING1").open()
    assert disposed == [busy] and claimed == []

    # Missing expected endpoints
    bad_ep = FakeH2SUsbDev("BADEP01", endpoints=(0x02,))
    disposed, claimed, _ = _patch_usb(monkeypatch, [bad_ep])
    with pytest.raises(RuntimeError, match="missing expected endpoints"):
        H2SUsbTransport("BADEP01").open()
    assert disposed == [bad_ep] and claimed == []

    # Short write
    short_dev = FakeH2SUsbDev("SHORT01", short_write=True)
    disposed, _, _ = _patch_usb(monkeypatch, [short_dev])
    t = H2SUsbTransport("SHORT01")
    t.open()
    try:
        with pytest.raises(OSError, match="short write"):
            t.write(H2SFrameBuilder().build(_make_jpeg(), clock_ms=1))
    finally:
        t.close()
    assert short_dev in disposed

    # Reply timeout fails closed
    timeout_dev = FakeH2SUsbDev("TOUT001", read_error=TimeoutError("usb read timed out"))
    disposed, _, _ = _patch_usb(monkeypatch, [timeout_dev])
    t = H2SUsbTransport("TOUT001")
    t.open()
    try:
        with pytest.raises(OSError, match="reply failed"):
            t.write(H2SFrameBuilder().build(_make_jpeg(), clock_ms=1))
    finally:
        t.close()
    assert timeout_dev in disposed

    # Empty reply fails closed
    empty_dev = FakeH2SUsbDev("EMPTY01", reply=b"")
    disposed, _, _ = _patch_usb(monkeypatch, [empty_dev])
    t = H2SUsbTransport("EMPTY01")
    t.open()
    try:
        with pytest.raises(OSError, match="empty reply"):
            t.write(H2SFrameBuilder().build(_make_jpeg(), clock_ms=1))
    finally:
        t.close()
    assert empty_dev in disposed


# --- config, media_screens, and state/screens.toml [h2s] -----------------------------------------

def test_media_screens_appends_cooler_without_changing_load_screens(tmp_path, monkeypatch):
    monkeypatch.setattr("podle.config.home", lambda: tmp_path)
    repo_devices = Path(__file__).parents[1] / "devices.toml"
    (tmp_path / "devices.toml").write_text(repo_devices.read_text(encoding="utf-8"), encoding="utf-8")

    tl = load_screens()
    assert len(tl) == 3 and all(s.kind == "tl" and s.spec.shape == "circle" and s.spec.size == 400 for s in tl)

    all_screens = media_screens()
    assert len(all_screens) == 4
    assert all_screens[:3] == tl
    cooler = all_screens[3]
    assert cooler.label == COOLER_SCREEN_LABEL
    assert cooler.serial == h2s_logical_serial("12:0e:e4:e5:66:e1") == "H2S-120EE4E566E1"
    assert cooler.kind == "h2s" and cooler.spec.shape == "square" and cooler.spec.size == 480
    assert cooler.spec.modes == ("off", "photo")
    assert cooler.usb_serial is None

    # [h2s] serial in state/screens.toml is read independently of screen_image()
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "screens.toml").write_text('[h2s]\nserial = "a034-test-pin"\n', encoding="utf-8")
    assert screen_image() is None
    assert h2s_usb_serial() == "A034-TEST-PIN"
    assert media_screens()[3].usb_serial == "A034-TEST-PIN"


def test_config_rejects_ambiguous_or_non_pump_screen_kind(tmp_path):
    with pytest.raises(ValueError, match="only a 'pump'"):
        Device(name="rear fans", mac="aa:bb:cc:dd:ee:ff", kind="fans", led_count=26, position="rear", fans=["f1"], screen_kind="h2s")
    with pytest.raises(ValueError, match="screen_kind"):
        Device(name="pump", mac="aa:bb:cc:dd:ee:ff", kind="pump", led_count=24, screen_kind="bogus")

    # Two H2S pumps refused
    toml = tmp_path / "devices.toml"
    toml.write_text(
        '[[device]]\nname = "p1"\nmac = "11:22:33:44:55:66"\nkind = "pump"\nled_count = 24\nscreen_kind = "h2s"\n'
        '[[device]]\nname = "p2"\nmac = "11:22:33:44:55:77"\nkind = "pump"\nled_count = 24\nscreen_kind = "h2s"\n',
        encoding="utf-8",
    )
    assert len(load_devices(toml)) == 2
    with pytest.raises(ValueError, match="at most one"):
        media_screens(toml)

    # Fan-only devices.toml preserves fan-only inventory
    fan_only = tmp_path / "fan_only.toml"
    fan_only.write_text(
        '[[device]]\nname = "rear fans"\nmac = "11:22:33:44:55:66"\nkind = "fans"\nposition = "rear"\n'
        'segments = 1\nled_count = 26\nfans = ["rear LCD"]\n'
        '[[screen]]\nserial = "E6920940141F0866"\nlabel = "rear LCD"\n',
        encoding="utf-8",
    )
    assert len(media_screens(fan_only)) == 1


# --- rendering, preview parity, worker isolation, and live gates ---------------------------------

def test_preview_and_first_payload_match_dimensions_and_all_four_corners(tmp_path):
    lib = ScreenLibrary(tmp_path / "lib")
    pic = lib.add(_quadrant_png(), "quads.png")
    tl_s = Screen("E6920940141F0866", "rear LCD", index=1)
    h2s_s = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=2, kind="h2s")

    tl_rec: dict[str, DryRunH2STransport | tl_lcd.DryRunScreenTransport] = {}
    h2s_rec: dict[str, DryRunH2STransport] = {}

    def make_tl(ser):
        t = tl_lcd.DryRunScreenTransport(ser)
        tl_rec[ser] = t
        return t

    def make_h2s(ser):
        t = DryRunH2STransport(ser)
        h2s_rec[ser] = t
        return t

    mgr = ScreenManager([tl_s, h2s_s], send=False, transport_factory=make_tl, h2s_transport_factory=make_h2s, library=lib)
    mgr.start()
    try:
        crop = Placement(x=0.0, y=0.0, zoom=1.0, rotate=0)
        tl_prev = mgr.preview(tl_s.serial, pic["id"], crop)
        h2s_prev = mgr.preview(h2s_s.serial, pic["id"], crop)
        mgr.set_pick(tl_s.serial, pic["id"], crop, show=True)
        mgr.set_pick(h2s_s.serial, pic["id"], crop, show=True)
        for w in mgr.workers.values():
            assert w.wait_idle(5.0)

        # Decode preview and verify exact byte parity with transmitted payload
        tl_sent = tl_rec[tl_s.serial].frames[-1]
        h2s_sent = h2s_rec[h2s_s.serial].frames[-1]
        assert tl_sent[512 : 512 + len(tl_prev)] == tl_prev
        assert h2s_sent[512:] == h2s_prev

        with Image.open(io.BytesIO(tl_prev)) as im_tl, Image.open(io.BytesIO(h2s_prev)) as im_h2s:
            assert im_tl.size == (400, 400)
            assert im_h2s.size == (480, 480)
            # All four corners on the 480x480 square image hold their exact colors (no circle mask)
            tl_px = im_h2s.getpixel((4, 4))
            tr_px = im_h2s.getpixel((475, 4))
            bl_px = im_h2s.getpixel((4, 475))
            br_px = im_h2s.getpixel((475, 475))
            assert tl_px[0] > 200 and tl_px[1] < 60 and tl_px[2] < 60
            assert tr_px[1] > 200 and tr_px[0] < 60 and tr_px[2] < 60
            assert bl_px[2] > 200 and bl_px[0] < 60 and bl_px[1] < 60
            assert br_px[0] > 200 and br_px[1] > 200 and br_px[2] < 60
    finally:
        mgr.close()


def test_h2s_live_gates_mode_limits_and_no_auto_retry_or_revival(tmp_path):
    lib = ScreenLibrary(tmp_path / "lib")
    pic = lib.add(_quadrant_png(), "still.png")
    tl_s = Screen("E6920940141F0866", "rear LCD", index=1)
    h2s_s = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=2, kind="h2s", usb_serial=None)

    # 1. A live run that may not write the cooler (--no-lcd, standalone phone) refuses it even when pinned
    mgr = ScreenManager([tl_s, replace(h2s_s, usb_serial="PINNED123")], send=True,
                        transport_factory=tl_lcd.DryRunScreenTransport, library=lib)
    mgr.start()
    try:
        st = {s["serial"]: s for s in mgr.state()["screens"]}
        assert st[tl_s.serial]["available"] is True and st[tl_s.serial]["sending"] is True
        assert st[h2s_s.serial]["available"] is False and st[h2s_s.serial]["sending"] is False
        assert "--no-lcd" in st[h2s_s.serial]["unavailable_reason"]
        # Preview & saving pick still work offline while Show/Play is refused
        assert len(mgr.preview(h2s_s.serial, pic["id"])) > 0
        mgr.set_pick(h2s_s.serial, pic["id"], Placement(zoom=1.5), show=False)
        with pytest.raises(Refused, match="--no-lcd"):
            mgr.play(h2s_s.serial, pic["id"])
        # Fan-only modes refused on H2S
        for bad_mode in ("identify", "stats"):
            with pytest.raises(Refused, match="does not support"):
                mgr.set_mode(bad_mode, [h2s_s.serial])
        # Stop is always safe and idempotent
        mgr.set_mode("off", [h2s_s.serial])
    finally:
        mgr.close()

    # 2. No USB serial pin means no live cooler sends
    mgr2 = ScreenManager([tl_s, h2s_s], send=True, cooler_live=True,
                         transport_factory=tl_lcd.DryRunScreenTransport, library=lib)
    try:
        st = {s["serial"]: s for s in mgr2.state()["screens"]}
        assert st[h2s_s.serial]["available"] is False
        assert "state/screens.toml" in st[h2s_s.serial]["unavailable_reason"]
        with pytest.raises(Refused, match="state/screens.toml"):
            mgr2.play(h2s_s.serial, pic["id"])
    finally:
        mgr2.close()

    # 3. Live H2S error does NOT auto-retry, closes handle, and Stop releases handle
    opens, closes = [], []
    fail_now = {"on": True}
    in_write = threading.Event()
    release_write = threading.Event()

    class ControlledH2S:
        def __init__(self, serial):
            self.serial = serial

        def open(self):
            opens.append(self.serial)

        def write(self, frame):
            check_h2s_frame(frame)
            if fail_now["on"]:
                raise OSError("usb disconnect")
            in_write.set()
            release_write.wait(2.0)

        def close(self):
            closes.append(self.serial)

    pinned = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=2, kind="h2s", usb_serial="PINNED123")
    mgr3 = ScreenManager(
        [tl_s, pinned],
        send=True,
        cooler_live=True,
        transport_factory=tl_lcd.DryRunScreenTransport,
        h2s_transport_factory=ControlledH2S,
        library=lib,
    )
    mgr3.start()
    try:
        mgr3.play(pinned.serial, pic["id"])
        assert mgr3.workers[pinned.serial].wait_idle(5.0)
        assert opens == ["PINNED123"] and closes == ["PINNED123"]
        st = {s["serial"]: s for s in mgr3.state()["screens"]}[pinned.serial]
        assert "usb disconnect" in st["error"] and st["sending"] is True
        # Wait briefly: must NOT auto-retry on H2S
        time.sleep(0.15)
        assert opens == ["PINNED123"]

        # Fan screen stays completely unaffected
        mgr3.play(tl_s.serial, pic["id"])
        assert mgr3.workers[tl_s.serial].wait_idle(5.0)
        assert {s["serial"]: s for s in mgr3.state()["screens"]}[tl_s.serial]["frames"] == 1

        # Fresh explicit Play succeeds, then Stop during in-flight write closes handle without reviving
        fail_now["on"] = False
        mgr3.play(pinned.serial, pic["id"])
        assert in_write.wait(2.0)
        mgr3.set_mode("off", [pinned.serial])
        release_write.set()
        deadline = time.monotonic() + 2.0
        while len(closes) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(closes) == 2
        st2 = {s["serial"]: s for s in mgr3.state()["screens"]}[pinned.serial]
        assert st2["mode"] == "off" and st2["frames"] == 1 and st2["error"] is None
    finally:
        release_write.set()
        mgr3.close()


def test_h2s_clips_work_in_dry_run_and_are_refused_live(tmp_path):
    lib = ScreenLibrary(tmp_path / "lib")
    # Build a 3-frame animated GIF
    frames = [Image.new("RGB", (128, 128), c) for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=125, loop=0)
    gif_item = lib.add(buf.getvalue(), "anim.gif")
    assert gif_item["frames"] >= 2

    pinned = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=1, kind="h2s", usb_serial="PIN1")

    # Dry run allows clip playback at 480x480
    rec: dict[str, DryRunH2STransport] = {}
    mgr_dry = ScreenManager([pinned], send=False, h2s_transport_factory=lambda s: rec.setdefault(s, DryRunH2STransport(s)), library=lib)
    mgr_dry.start()
    try:
        mgr_dry.play(pinned.serial, gif_item["id"])
        deadline = time.monotonic() + 3.0
        while rec.get("PIN1") is None or rec["PIN1"].count < 2:
            if time.monotonic() > deadline:
                break
            time.sleep(0.03)
        assert rec["PIN1"].count >= 2
        with Image.open(io.BytesIO(rec["PIN1"].frames[-1][512:])) as im:
            assert im.size == (480, 480)
        mgr_dry.set_mode("off", [pinned.serial])
    finally:
        mgr_dry.close()

    # A live run refuses clips on both Play and Photo without mutating state
    mgr_live = ScreenManager(
        [pinned],
        send=True,
        cooler_live=True,
        h2s_transport_factory=DryRunH2STransport,
        library=lib,
    )
    try:
        with pytest.raises(Refused, match="supervised still test"):
            mgr_live.play(pinned.serial, gif_item["id"])
        mgr_live.set_pick(pinned.serial, gif_item["id"], show=False)
        with pytest.raises(Refused, match="supervised still test"):
            mgr_live.set_mode("photo", [pinned.serial])
        assert mgr_live.state()["screens"][0]["mode"] == "off"
    finally:
        mgr_live.close()


def test_all_screen_modes_in_a_dry_run_reach_every_screen_that_supports_them(tmp_path):
    lib = ScreenLibrary(tmp_path / "lib")
    pic = lib.add(_quadrant_png(), "still.png")
    fan = Screen("E6920940141F0866", "rear LCD", index=1)
    cooler = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=2, kind="h2s")
    mgr = ScreenManager([fan, cooler], library=lib)

    def modes():
        return [s["mode"] for s in mgr.state()["screens"]]

    try:
        for screen in (fan, cooler):
            mgr.set_pick(screen.serial, pic["id"])
        mgr.set_mode("identify")
        assert modes() == ["identify", "off"]
        mgr.set_mode("photo")
        assert modes() == ["photo", "photo"]
    finally:
        mgr.close()


_PHONE_PAGE_RUNNER = r"""
const vm = require("node:vm");
const base = process.argv[1];
(async () => {
  const html = await (await fetch(base)).text();
  const elements = {};
  const listeners = [];
  const makeNode = tag => ({
    tag, value: "", textContent: "", className: "", checked: false, dataset: {}, children: [],
    classList: { toggle() {} },
    append(...kids) { this.children.push(...kids); },
    replaceChildren(...kids) { this.children = kids.filter(Boolean); },
    addEventListener() {}, setAttribute() {},
  });
  const element = id => elements[id] ||= Object.assign(makeNode("div"), {
    firstElementChild: makeNode("legend"),
  });
  const walk = (root, pred, out = []) => {
    for (const c of root.children || []) { if (pred(c)) out.push(c); walk(c, pred, out); }
    return out;
  };
  const context = {
    document: {
      getElementById: element,
      createElement: makeNode,
      addEventListener(ev, fn) { if (ev === "visibilitychange") listeners.push(fn); },
      querySelector: sel => sel === "#screens input:checked"
        ? walk(element("screens"), n => n.tag === "input" && n.checked)[0] || null : null,
      querySelectorAll: sel => sel === "#screens .state"
        ? walk(element("screens"), n => n.className === "state") : [],
    },
    location: { search: "?target=h2s" },
    fetch: (path, options) => fetch(new URL(path, base), options),
    URL: { createObjectURL: () => "blob:preview", revokeObjectURL() {} },
    URLSearchParams, setTimeout,
  };
  vm.runInNewContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
  for (let i = 0; i < 200 && element("preview").hidden !== false; i++) await new Promise(r => setTimeout(r, 25));
  const rows = () => walk(element("screens"), n => n.className === "state");
  const shows = [];
  for (let i = 0; i < 2; i++) {
    await element("show").onclick();
    const before = rows()[0];
    for (const fn of listeners) fn();
    for (let j = 0; j < 200 && rows()[0] === before; j++) await new Promise(r => setTimeout(r, 25));
    shows.push({ note: element("note").textContent, error: element("error").textContent, row: rows()[0].textContent });
  }
  console.log(JSON.stringify(shows));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the phone page's script")
def test_the_phone_page_reports_what_the_cooler_did_with_each_show(tmp_path):
    lib = ScreenLibrary(tmp_path / "lib")
    pic = lib.add(_quadrant_png(), "still.png")
    pinned = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=1, kind="h2s", usb_serial="PIN1")
    opens = []

    class UnpluggedOnce(DryRunH2STransport):
        def open(self):
            time.sleep(0.1)
            opens.append(self.serial)
            if len(opens) == 1:
                raise OSError("usb unplugged")
            super().open()

    mgr = ScreenManager([pinned], send=True, cooler_live=True, h2s_transport_factory=UnpluggedOnce, library=lib)
    mgr.set_pick(pinned.serial, pic["id"])
    mgr.start()
    srv = PhoneServer(mgr, "secret", "127.0.0.1", port=0)
    srv.open()
    try:
        done = subprocess.run(
            ["node", "-e", _PHONE_PAGE_RUNNER, srv.url], capture_output=True, text=True, timeout=60, check=True
        )
    finally:
        srv.close()
        mgr.close()
    failed, sent = json.loads(done.stdout)
    assert "usb unplugged" in failed["error"] and "Showing" not in failed["note"]
    assert failed["row"] == "not answering"
    assert sent == {"note": "Showing on CPU cooler.", "error": "", "row": "playing"}


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the phone page's script")
def test_the_phone_page_calls_a_refused_clip_on_a_live_cooler_a_picture_problem(tmp_path):
    lib = ScreenLibrary(tmp_path / "lib")
    frames = [Image.new("RGB", (64, 64), color) for color in ((250, 20, 20), (20, 250, 20))]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=125, loop=0)
    clip = lib.add(buf.getvalue(), "anim.gif")
    pinned = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=1, kind="h2s", usb_serial="PIN1")
    mgr = ScreenManager([pinned], send=True, cooler_live=True, h2s_transport_factory=DryRunH2STransport, library=lib)
    mgr.set_pick(pinned.serial, clip["id"])
    mgr.start()
    srv = PhoneServer(mgr, "secret", "127.0.0.1", port=0)
    srv.open()
    try:
        done = subprocess.run(
            ["node", "-e", _PHONE_PAGE_RUNNER, srv.url], capture_output=True, text=True, timeout=60, check=True
        )
    finally:
        srv.close()
        mgr.close()
    for refused in json.loads(done.stdout):
        assert refused["error"] == "Not shown."
        assert refused["note"].startswith("Animated clips on the CPU cooler")
        assert refused["row"] == "picture problem"


_PHONE_RECOVERY_RUNNER = r"""
const vm = require("node:vm");
const base = process.argv[1];
const mode = process.argv[2];
(async () => {
  const html = await (await fetch(base)).text();
  const elements = {};
  const listeners = {};
  const makeNode = tag => ({
    tag, value: "", textContent: "", className: "", checked: false, hidden: true, dataset: {}, children: [],
    classList: { toggle() {} },
    append(...kids) { this.children.push(...kids); },
    replaceChildren(...kids) { this.children = kids.filter(Boolean); },
    addEventListener() {}, setAttribute() {},
  });
  const element = id => elements[id] ||= Object.assign(makeNode("div"), {
    firstElementChild: makeNode("legend"),
  });
  const walk = (root, pred, out = []) => {
    for (const c of root.children || []) { if (pred(c)) out.push(c); walk(c, pred, out); }
    return out;
  };
  const states = () => walk(element("screens"), n => n.className === "state").map(n => n.textContent);
  const picked = () => walk(element("screens"), n => n.tag === "input" && n.checked)[0]?.value || "";
  const wait = async pred => {
    for (let i = 0; i < 200 && !pred(); i++) await new Promise(r => setTimeout(r, 20));
  };
  let offline = ["initial-offline", "cancel-then-reconnect", "refused-upload"].includes(mode);
  const doc = {
    hidden: false,
    getElementById: element,
    createElement: makeNode,
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    querySelector: sel => sel === "#screens input:checked"
      ? walk(element("screens"), n => n.tag === "input" && n.checked)[0] || null : null,
    querySelectorAll: sel => sel === "#screens .state"
      ? walk(element("screens"), n => n.className === "state") : [],
  };
  const context = {
    document: doc,
    location: { search: "?target=h2s" },
    fetch: (path, options) => offline ? Promise.reject(new TypeError("offline")) : fetch(new URL(path, base), options),
    URL: { createObjectURL: () => "blob:preview", revokeObjectURL() {} },
    URLSearchParams, setTimeout,
  };
  vm.runInNewContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
  if (mode === "preview-recovery") {
    await wait(() => element("preview").hidden === false);
    offline = true;
    element("rotate").onclick();
    await wait(() => element("mode").textContent === "not connected");
    const dropped = { mode: element("mode").textContent, states: states(), error: element("error").textContent };
    offline = false;
    element("rotate").onclick();
    await wait(() => element("mode").textContent !== "not connected" && element("error").textContent === "");
    const recovered = { mode: element("mode").textContent, states: states(), error: element("error").textContent };
    console.log(JSON.stringify({ dropped, recovered }));
  } else if (mode === "cancel-keeps-fan") {
    await wait(() => element("preview").hidden === false);
    const radios = walk(element("screens"), n => n.tag === "input");
    const fanRadio = radios.find(r => !r.checked);
    for (const r of radios) r.checked = r === fanRadio;
    element("screens").onchange();
    await wait(() => element("preview").hidden === true);
    element("file").onclick();
    element("file").oncancel();
    for (let i = 0; i < 50; i++) await new Promise(r => setTimeout(r, 20));
    console.log(JSON.stringify({
      picked: picked(),
      fan: fanRadio.value,
      shape: element("face").dataset.shape,
      previewHidden: element("preview").hidden,
    }));
  } else {
    await wait(() => element("mode").textContent === "not connected");
    if (mode === "cancel-then-reconnect" || mode === "refused-upload") element("file").onclick();
    const dropped = { mode: element("mode").textContent, picked: picked(), error: element("error").textContent };
    offline = false;
    if (mode === "refused-upload") {
      element("file").files = [{ name: "notes.txt", type: "text/plain" }];
      await element("file").onchange();
    } else {
      for (const fn of listeners.visibilitychange || []) fn();
    }
    if (mode === "cancel-then-reconnect") {
      for (let i = 0; i < 25; i++) await new Promise(r => setTimeout(r, 20));
      element("file").oncancel();
    }
    await wait(() => element("preview").hidden === false && element("mode").textContent !== "not connected");
    const recovered = {
      mode: element("mode").textContent,
      picked: picked(),
      shape: element("face").dataset.shape,
      previewHidden: element("preview").hidden,
      error: element("error").textContent,
    };
    console.log(JSON.stringify({ dropped, recovered }));
  }
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the phone page's script")
def test_the_phone_page_recovers_from_network_loss_on_preview_and_visibility(tmp_path):
    lib = ScreenLibrary(tmp_path / "lib")
    pic = lib.add(_quadrant_png(), "still.png")
    fan = Screen("E6920940141F0866", "rear LCD", index=1)
    cooler = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=2, kind="h2s", usb_serial="PIN1")
    mgr = ScreenManager([fan, cooler], send=False, h2s_transport_factory=DryRunH2STransport, library=lib)
    mgr.set_pick(cooler.serial, pic["id"])
    mgr.start()
    srv = PhoneServer(mgr, "secret", "127.0.0.1", port=0)
    srv.open()
    try:
        preview_out = subprocess.run(
            ["node", "-e", _PHONE_RECOVERY_RUNNER, srv.url, "preview-recovery"],
            capture_output=True, text=True, timeout=60, check=True,
        )
        initial_out = subprocess.run(
            ["node", "-e", _PHONE_RECOVERY_RUNNER, srv.url, "initial-offline"],
            capture_output=True, text=True, timeout=60, check=True,
        )
        cancel_out = subprocess.run(
            ["node", "-e", _PHONE_RECOVERY_RUNNER, srv.url, "cancel-then-reconnect"],
            capture_output=True, text=True, timeout=60, check=True,
        )
        refused_out = subprocess.run(
            ["node", "-e", _PHONE_RECOVERY_RUNNER, srv.url, "refused-upload"],
            capture_output=True, text=True, timeout=60, check=True,
        )
        keep_fan_out = subprocess.run(
            ["node", "-e", _PHONE_RECOVERY_RUNNER, srv.url, "cancel-keeps-fan"],
            capture_output=True, text=True, timeout=60, check=True,
        )
    finally:
        srv.close()
        mgr.close()

    preview_res = json.loads(preview_out.stdout)
    assert preview_res["dropped"] == {
        "mode": "not connected",
        "states": ["unknown", "unknown"],
        "error": "No answer from the PC.",
    }
    assert preview_res["recovered"]["mode"] == "square 480x480 - dry run - nothing is sent"
    assert preview_res["recovered"]["states"] == ["no picture", "stopped"]
    assert preview_res["recovered"]["error"] == ""

    initial_res = json.loads(initial_out.stdout)
    assert initial_res["dropped"] == {
        "mode": "not connected",
        "picked": "",
        "error": "No answer from the PC.",
    }
    recovered = {
        "mode": "square 480x480 - dry run - nothing is sent",
        "picked": cooler.serial,
        "shape": "square",
        "previewHidden": False,
        "error": "",
    }
    assert initial_res["recovered"] == recovered
    assert json.loads(cancel_out.stdout)["recovered"] == recovered
    assert json.loads(refused_out.stdout)["recovered"] == {**recovered, "error": "File not added."}

    keep_fan = json.loads(keep_fan_out.stdout)
    assert keep_fan["picked"] == fan.serial
    assert keep_fan["picked"] == keep_fan["fan"]
    assert keep_fan["shape"] == "circle"
    assert keep_fan["previewHidden"] is True


_PHONE_PICK_RECOVERY_RUNNER = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const base = process.argv[1];
const pickedPath = process.argv[2];
const bytes = fs.readFileSync(pickedPath);
(async () => {
  const html = await (await fetch(base)).text();
  const elements = {};
  const listeners = {};
  const makeNode = tag => ({
    tag, value: "", textContent: "", className: "", checked: false, hidden: true, dataset: {}, children: [], files: [],
    classList: { toggle() {} },
    append(...kids) { this.children.push(...kids); },
    replaceChildren(...kids) { this.children = kids.filter(Boolean); },
    addEventListener() {}, setAttribute() {},
  });
  const element = id => elements[id] ||= Object.assign(makeNode("div"), {
    firstElementChild: makeNode("legend"),
  });
  const walk = (root, pred, out = []) => {
    for (const c of root.children || []) { if (pred(c)) out.push(c); walk(c, pred, out); }
    return out;
  };
  const picked = () => walk(element("screens"), n => n.tag === "input" && n.checked)[0]?.value || "";
  const wait = async pred => {
    for (let i = 0; i < 200 && !pred(); i++) await new Promise(r => setTimeout(r, 20));
  };
  let offline = true;
  let releaseState = null;
  const heldState = new Promise(r => { releaseState = r; });
  let holdNextState = false;
  let loadDone = false;
  const doc = {
    hidden: false,
    getElementById: element,
    createElement: makeNode,
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    querySelector: sel => sel === "#screens input:checked"
      ? walk(element("screens"), n => n.tag === "input" && n.checked)[0] || null : null,
    querySelectorAll: sel => sel === "#screens .state"
      ? walk(element("screens"), n => n.className === "state") : [],
  };
  let shown = null;
  const context = {
    document: doc,
    location: { search: "?target=h2s" },
    fetch: (path, options = {}) => {
      if (offline) return Promise.reject(new TypeError("offline"));
      const url = new URL(path, base);
      const leaf = url.pathname.split("/").pop();
      if (leaf === "state" && holdNextState) {
        holdNextState = false;
        return heldState.then(() => fetch(url, options).then(r => { loadDone = true; return r; }));
      }
      if (leaf === "upload") {
        return fetch(url, { method: "POST", body: bytes, headers: { "Content-Type": "image/png" } });
      }
      if (leaf === "show" && options.body) shown = JSON.parse(options.body).image;
      return fetch(url, options);
    },
    URL: { createObjectURL: () => "blob:preview", revokeObjectURL() {} },
    URLSearchParams, setTimeout,
  };
  vm.runInNewContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
  await wait(() => element("mode").textContent === "not connected");
  element("file").files = [{ name: "picked.png", type: "image/png" }];
  offline = false;
  holdNextState = true;
  for (const fn of listeners.visibilitychange || []) fn();
  await element("file").onchange();
  await wait(() => element("note").textContent.startsWith("Added"));
  releaseState();
  await wait(() => loadDone);
  for (const fn of listeners.visibilitychange || []) fn();
  await wait(() => element("preview").hidden === false && element("mode").textContent !== "not connected");
  await element("show").onclick();
  console.log(JSON.stringify({
    shown,
    picked: picked(),
    shape: element("face").dataset.shape,
    note: element("note").textContent,
    error: element("error").textContent,
  }));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the phone page's script")
def test_the_phone_page_keeps_a_file_pick_across_visibility_reconnect(tmp_path):
    lib = ScreenLibrary(tmp_path / "lib")
    saved = lib.add(_quadrant_png(), "still.png")
    picked_bytes = _quadrant_png((800, 800))
    picked_path = tmp_path / "picked.png"
    picked_path.write_bytes(picked_bytes)
    picked_id = hashlib.sha256(picked_bytes).hexdigest()[:16]
    fan = Screen("E6920940141F0866", "rear LCD", index=1)
    cooler = Screen("H2S-120EE4E566E1", COOLER_SCREEN_LABEL, index=2, kind="h2s", usb_serial="PIN1")
    mgr = ScreenManager([fan, cooler], send=False, h2s_transport_factory=DryRunH2STransport, library=lib)
    mgr.set_pick(cooler.serial, saved["id"])
    mgr.start()
    srv = PhoneServer(mgr, "secret", "127.0.0.1", port=0)
    srv.open()
    try:
        done = subprocess.run(
            ["node", "-e", _PHONE_PICK_RECOVERY_RUNNER, srv.url, str(picked_path)],
            capture_output=True, text=True, timeout=60, check=True,
        )
    finally:
        cooler_image = next(s["image"] for s in mgr.state()["screens"] if s["serial"] == cooler.serial)
        srv.close()
        mgr.close()

    shown = json.loads(done.stdout)
    assert shown["error"] == ""
    assert shown["note"] == "Dry run: would show on CPU cooler."
    assert shown["shown"] == picked_id
    assert shown["shown"] != saved["id"]
    assert shown["picked"] == cooler.serial
    assert shown["shape"] == "square"
    assert cooler_image == picked_id


def test_h2s_frame_builder_has_no_memory_growth_across_repeated_frames():
    builder = H2SFrameBuilder()
    jpg_a = _make_jpeg(color=(255, 158, 216))
    jpg_b = _make_jpeg(color=(92, 225, 230))
    for i in range(10):
        check_h2s_frame(builder.build(jpg_a if i % 2 else jpg_b, clock_ms=i))

    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        for i in range(200):
            frame = builder.build(jpg_a if i % 2 else jpg_b, clock_ms=i)
            assert len(frame) > HEADER_BLOCK_LEN
        after = tracemalloc.take_snapshot()
        growth = sum(s.size_diff for s in after.compare_to(before, "lineno") if s.size_diff > 0)
        assert growth < 64 * 1024, f"H2SFrameBuilder grew by {growth} bytes"
    finally:
        tracemalloc.stop()
