"""The fixed-full cooling loop as a dry run, and what keeps a real one locked. Nothing here opens USB.

The fan map comes from the synthetic captures, which prove nothing about the real fans.
"""

import contextlib
import gc
import itertools
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from conftest import PUMP_AND_STRIMERS, stub_encode
from podle.outputs.wireless import WirelessUploadError
from podle.cooling import fan_reference as fr
from podle.cooling.loop import CoolingLoop, SimulatedReceiver, read_inventories
from podle.signals import SIGNALS
from podle.wireless import inventory, registry
from podle.wireless.aio import PumpConflict, pump_code_of
from podle.wireless.fake_rx import FakeDevice, FakeRx
from podle.wireless.transport import DryRunTransport, UsbTransport
from test_serve import StubSignal, dry_wireless, make_controller
from test_wireless_output import make_output, wait_idle

FIXTURES = Path(__file__).parent / "fixtures"
LCONNECT = FIXTURES / "lconnect-2026-12-15"
CAPTURES = FIXTURES / "fan-reference" / "synthetic.json"
REAR, SIDE, BOTTOM = "c5:94:53:62:32:e1", "32:d6:ee:72:ab:3c", "78:f3:ae:72:ab:3c"
PUMP = "12:0e:e4:e5:66:e1"
NAMES = {REAR: "rear fans", SIDE: "side fans", BOTTOM: "bottom fans", PUMP: "HS II S1"}
CHANGED = "stale fan map: the bindings changed since the reference captures; restart with a new capture"
UNREAD = "stale fan map: the inventory could not be read as one consistent list; restart once L-Connect's list is intact"


@pytest.fixture(scope="module")
def snap():
    return inventory.build_snapshot(inventory.read_vendor_files(LCONNECT))


@pytest.fixture(scope="module")
def ref_map(snap):
    return fr.compare(fr.load_captures(CAPTURES), snap)


class Rig:
    def __init__(self, ref_map, snap, tmp_path):
        self.rx, self.t = FakeRx(), 0.0
        self.writes, self.fail, self.read_error = [], None, None
        self.beat = tmp_path / "heartbeat"
        self.loop = CoolingLoop(ref_map, snap, NAMES, self.read, self.write, inventories=lambda: (snap,),
                                heartbeat=self.beat, clock=lambda: self.t)

    def read(self, pages):
        if self.read_error:
            raise self.read_error
        return self.rx.read_status(pages)

    def write(self, fans, pump):
        if self.fail:
            raise self.fail
        self.writes.append(({c.group: c.duty.counts for c in fans}, pump))

    def run(self, steps=1, dt=1.0):
        """What the last step wrote, or None."""
        for _ in range(steps):
            self.t += dt
            self.rx.advance(dt)
            before = len(self.writes)
            self.loop.step()
        return self.writes[-1] if len(self.writes) > before else None

    @property
    def beats(self):
        return int(self.beat.read_text()) if self.beat.exists() else 0


@pytest.fixture
def rig(ref_map, snap, tmp_path):
    return Rig(ref_map, snap, tmp_path)


FULL = ({REAR: 255, SIDE: 255, BOTTOM: 255}, 0)


# --- what it writes ------------------------------------------------------------------------------

def test_nothing_is_written_until_the_readings_are_proven_fresh(rig):
    assert rig.run(2) is None and rig.loop.as_dict()["state"] == "starting"
    assert rig.run() == FULL
    assert rig.beats == 1


def test_every_group_and_the_pump_are_held_at_full(rig):
    assert rig.run(10) == FULL
    assert rig.loop.as_dict()["state"] == "ok" and rig.beats == 8


def test_a_group_already_at_full_is_not_written_again(rig):
    """The fan command is also the binding command, so it goes out only when it has work to do."""
    for mac, pwm in ((REAR, 255), (SIDE, 250), (BOTTOM, 249)):
        rig.rx.set(mac, pwm=(pwm,) * 4)
    assert rig.run(5) == ({BOTTOM: 255}, 0)
    rig.rx.set(REAR, pwm=(181,) * 4)
    assert rig.run() == ({REAR: 255, BOTTOM: 255}, 0)


def test_a_receiver_that_knows_more_devices_is_asked_for_more_pages(rig):
    strangers = [FakeDevice(f"aa:00:00:00:00:{i:02x}", rx_type=i, master_mac="bb:00:00:00:00:01") for i in range(6)]
    rig.rx.devices = strangers + rig.rx.devices
    assert rig.run(4) == FULL


# --- when it can't prove it is cooling, the heartbeat stops ----------------------------------------

def test_a_rebound_group_gets_no_write_and_stops_the_heartbeat(rig):
    rig.run(5)
    beats = rig.beats
    rig.rx.set(BOTTOM, rx_type=3)
    assert rig.run() is None
    rig.rx.set(BOTTOM, rx_type=10)
    rig.run(10)
    assert rig.beats == beats and rig.loop.as_dict()["state"] == "unverified"


def test_a_stale_group_gets_no_write_while_the_rest_stay_at_full(rig):
    rig.run(5)
    rig.rx.freeze(BOTTOM)
    rig.run(4)
    beats = rig.beats
    assert rig.run(5) == ({REAR: 255, SIDE: 255}, 0)
    assert rig.beats == beats


def test_a_lost_link_stops_every_write_and_the_heartbeat(rig):
    rig.run(5)
    beats = rig.beats
    rig.read_error = OSError("unplugged")
    assert rig.run(5) is None and rig.beats == beats


def test_a_failed_write_costs_its_beat_and_is_tried_again(rig):
    rig.run(5)
    beats, rig.fail = rig.beats, OSError("timeout")
    rig.run(3)
    assert rig.beats == beats and "timeout" in rig.loop.as_dict()["error"]
    rig.fail = None
    assert rig.run() == FULL and rig.beats == beats + 1
    assert "write-error" in rig.loop.as_dict()["faults"]


def test_one_damaged_reply_is_ridden_out_but_not_a_run_of_them(rig):
    rig.run(5)
    rig.rx.corrupt = bytes(434)
    assert rig.run() == FULL
    for _ in range(5):
        rig.rx.corrupt = bytes(434)
        last = rig.run()
    assert last is None


def test_waking_from_sleep_hands_cooling_back(rig):
    """The clock runs through a sleep, so nothing is verified on waking and the beats stop for good."""
    rig.run(5)
    beats = rig.beats
    rig.run(dt=3600)
    assert "missed-deadline" in rig.loop.as_dict()["faults"]
    rig.run(10)
    assert rig.beats == beats


def test_a_crash_in_a_step_is_reported_and_the_loop_goes_on(rig, monkeypatch):
    steps = threading.Semaphore(0)

    def step():
        steps.release()
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.loop, "step", step)
    monkeypatch.setattr(rig.loop, "_clock", itertools.count(0, 5).__next__)  # never waits
    rig.loop.open()
    try:
        assert steps.acquire(timeout=5) and steps.acquire(timeout=5)
    finally:
        rig.loop.close()
    assert rig.beats == 1  # only the one that starts the watchdog's count
    monkeypatch.undo()
    assert rig.loop.as_dict()["error"] == "RuntimeError: boom"


def test_a_map_captured_under_another_order_is_refused(ref_map, snap):
    from dataclasses import replace

    moved = replace(snap, bindings=snap.bindings[::-1])
    with pytest.raises(fr.StaleMapError, match="restart with a new capture"):
        CoolingLoop(ref_map, moved, NAMES, None, None, inventories=None)


# --- through the wireless output -------------------------------------------------------------------

@pytest.fixture
def managed(ref_map):
    out, t, clock = make_output("cyberpunk")
    stub_encode(out)
    out._upload_device = lambda *a: None
    out.manage_cooling(ref_map.check_payload)
    out.open()
    yield out, t
    out.close()


def payloads(t):
    pk = list(t.packets)
    return [b"".join(p[4:] for p in pk[i : i + 4]) for i in range(0, len(pk), 4)]


def full(ref_map, snap, mac=REAR):
    return fr.encode_dry_run(ref_map, snap, mac, fr.FanDuty(255))


def test_cooling_writes_proven_fan_commands_and_the_pump_block(managed, ref_map, snap):
    out, t = managed
    out.write_cooling([full(ref_map, snap, m) for m in (REAR, SIDE, BOTTOM)], 0)
    sent = payloads(t)
    assert [p[1] for p in sent] == [0x10, 0x10, 0x10, 0x21]
    assert all(p[17:21] == b"\xff" * 4 for p in sent[:3]) and pump_code_of(sent[3]) == 0


def test_cooling_still_writes_while_lighting_is_suspended(managed, ref_map, snap):
    """A switch that failed part-way leaves lighting suspended until someone re-applies a profile."""
    out, t = managed
    out.pause_for_retarget()
    out.write_cooling([full(ref_map, snap)], 0)
    assert len(payloads(t)) == 2


def test_cooling_goes_between_the_devices_of_an_upload(managed, ref_map, snap):
    out, _ = managed
    order, first = [], threading.Event()

    def upload(device, *a):
        order.append(device.name)
        if len(order) == 1:
            first.set()
            end = time.monotonic() + 5
            while not out._transport_lock._urgent and time.monotonic() < end:
                time.sleep(0.001)

    out._upload_device = upload
    out._write_lcd = lambda *a: order.append("cooling")
    th = threading.Thread(target=lambda: (first.wait(5), out.write_cooling([], 0)))
    th.start()
    with out._transport_lock:
        out._upload_devices(out.devices, out.rf, *out._render_loop(("free",)))
    th.join(5)
    assert order.index("cooling") == 1 and len(order) == len(out.devices) + 1


@pytest.mark.parametrize("path", ["re-upload", "profile switch"])
def test_cooling_goes_out_while_loops_are_compressed(managed, ref_map, snap, monkeypatch, path):
    """Several loops compress at once, for longer than cooling can wait. Nothing of the upload may go first."""
    from podle.outputs import wireless

    out, t = managed
    del out._encode_loops  # the real one, with a codec that stays busy until cooling has written
    busy, cooled, order = threading.Event(), threading.Event(), []

    def fit_loop(loop):
        busy.set()
        return b"", 6 if cooled.wait(5) else 0

    def cool():
        assert busy.wait(5)
        out.write_cooling([full(ref_map, snap)], 0)
        order.append("cooling")
        cooled.set()

    monkeypatch.setattr(wireless, "fit_loop", fit_loop)
    out._upload_device = lambda device, *a: order.append(device.name)
    th = threading.Thread(target=cool)
    th.start()
    if path == "re-upload":
        out.send({})  # the worker takes it from here
        wait_idle(out, t)
    else:
        out.upload_current()
    th.join(5)
    assert set(out.stats.colour_bits.values()) == {6}, "cooling waited for the compressing"
    assert order == ["cooling", *(d.name for d in out.devices)]
    assert [p[1] for p in payloads(t)] == [0x10, 0x21]


def test_back_to_back_re_uploads_never_hold_cooling_for_more_than_one_device(managed, ref_map, snap):
    out, t = managed
    order, stop = [], threading.Event()

    def upload(device, *a):
        order.append(device.name)
        time.sleep(0.01)

    out._upload_device = upload

    def keep_uploading():
        end = time.monotonic() + 10  # so that cooling shut out for good fails the test instead of hanging it
        while not stop.is_set() and time.monotonic() < end:
            out._queue(("loop", loop))  # the next one is always waiting
            time.sleep(0.001)

    loop = out._render_loop(("free",))
    th = threading.Thread(target=keep_uploading)
    th.start()
    try:
        waited = []
        for _ in range(20):
            time.sleep(0.015)
            before = len(order)
            out.write_cooling([full(ref_map, snap)], 0)
            waited.append(len(order) - before)
    finally:
        stop.set()
        th.join(5)
    assert len(order) > 2 * len(out.devices), "the uploads were not back to back"
    assert max(waited) <= 1
    assert not out.stats.errors


def pump_blocks(t):
    return [p for p in payloads(t) if p[1] == 0x21]


def test_no_pump_block_goes_out_before_coolings_first_verified_write(managed, rig):
    out, t = managed
    rig.loop._write = out.write_cooling
    out.upload_current()
    out.send({})
    rig.run(2)
    wait_idle(out, t)
    assert not pump_blocks(t)
    rig.run()
    assert [pump_code_of(p) for p in pump_blocks(t)] == [0]


def test_after_a_sleep_no_path_writes_the_pump_block(managed, rig):
    out, t = managed
    rig.loop._write = out.write_cooling
    rig.run(5)
    before = len(pump_blocks(t))
    assert before
    for dt in (3600.0, 1.0, 1.0, 1.0, 1.0):
        rig.run(dt=dt)
        out._clock.t += dt
        out.send({})
        wait_idle(out, t)
    assert rig.loop.as_dict()["state"] == "unverified"
    assert len(pump_blocks(t)) == before


def test_a_profile_switch_reaches_the_pump_screen_in_coolings_next_block(managed):
    out, t = managed
    out.write_cooling([], 0)
    plan = out.prepare_retarget(out.theme, out._looper.render, out.params, lcd={"design": 2})
    out.upload_retarget(plan, out.render_retarget(plan, {}))
    out.apply_retarget(plan)
    out.send({})
    wait_idle(out, t)
    assert len(pump_blocks(t)) == 1
    out.write_cooling([], 0)
    assert pump_blocks(t)[-1][45] == 2  # the design byte, data/hydroshift-lcd/report.md


@pytest.mark.parametrize("rf_byte, value", [(2, 0), (14, 9), (16, 0), (16, 9), (17, 0), (17, 254), (30, 1)])
def test_the_dry_run_refuses_a_fan_command_that_is_not_proven(managed, ref_map, snap, rf_byte, value):
    out, t = managed
    cmd = full(ref_map, snap)
    bad = bytearray(cmd.payload)
    bad[rf_byte] = value
    with pytest.raises(fr.ReferenceError):
        out._transport.write_fan(bytes(bad), cmd.channel, cmd.rx_type)
    with pytest.raises(fr.ReferenceError):
        out._transport.write_fan(cmd.payload, cmd.channel, cmd.rx_type + 1)
    assert t.count == 0


@pytest.mark.parametrize("duty", [0, 6])
def test_the_dry_run_refuses_a_forbidden_duty(managed, ref_map, snap, duty):
    out, t = managed
    cmd = full(ref_map, snap)
    bad = cmd.payload[:17] + bytes([duty] * 4) + cmd.payload[21:]
    with pytest.raises(fr.ReferenceError, match="forbidden"):
        out._transport.write_fan(bad, cmd.channel, cmd.rx_type)
    assert t.count == 0


def test_a_run_that_does_not_manage_cooling_takes_no_fan_command(ref_map, snap):
    out, t, _ = make_output("cyberpunk")
    out.open()
    try:
        with pytest.raises(PumpConflict):
            out.write_cooling([], 0)
        cmd = full(ref_map, snap)
        with pytest.raises(PermissionError, match="does not manage cooling"):
            t.write_fan(cmd.payload, cmd.channel, cmd.rx_type)
    finally:
        out.close()


# --- Refresh after the bindings changed in L-Connect ------------------------------------------------

def edit_saved(root, change):
    path = root / "slv3" / "config" / "savedDevices.config"
    body = json.loads(path.read_text(encoding="utf-8-sig"))
    change(body["$values"])
    path.write_text(json.dumps(body), encoding="utf-8")


def row(rows, mac):
    return next(r for r in rows if r["MacStr"] == mac)


def reorder(rows):
    rows.reverse()


def rebind(rows):
    row(rows, BOTTOM).update(rx_type=3, target_rx_type=3)


def unbind(rows):
    row(rows, BOTTOM).update(bind_to_master=False)


@pytest.fixture
def lconnect(tmp_path, monkeypatch, snap):
    root = tmp_path / "lconnect"
    shutil.copytree(LCONNECT, root)
    monkeypatch.setenv("PODLE_LCONNECT_DATA", str(root))
    monkeypatch.setenv("PODLE_INVENTORY", str(tmp_path / "inventory.json"))
    inventory.write_snapshot(snap)
    return root


class Served:
    """A controller with a dry-run wireless output and the cooling loop on it, stepped by hand."""

    def __init__(self, source, devices, ref_map, snap, tmp_path):
        self.t, self.wire = 0.0, DryRunTransport()
        self.ctl, _ = make_controller(devices)
        self.ctl.switch("cyberpunk")
        self.out = dry_wireless(
            devices, self.ctl.theme, self.ctl.loop_render, self.ctl.wireless_params(),
            registry_source=registry.select(source), rf_devices=None, transport_factory=lambda: self.wire,
        )
        self.ctl.attach_wireless(self.out)
        self.out.manage_cooling(ref_map.check_payload)
        receiver = SimulatedReceiver(snap, clock=lambda: self.t)

        def reread():
            found = read_inventories(source)
            receiver.follow(found[0])
            return found

        self.beat = tmp_path / "heartbeat"
        self.ctl.cooling = CoolingLoop(ref_map, snap, NAMES, receiver, self.out.write_cooling, inventories=reread,
                                       heartbeat=self.beat, clock=lambda: self.t)
        self.out.open()

    def run(self, steps=1):
        """The RF payloads those steps wrote."""
        self.wire.packets.clear()
        for _ in range(steps):
            self.t += 1.0
            self.ctl.cooling.step()
        return payloads(self.wire)

    @property
    def beats(self):
        return int(self.beat.read_text()) if self.beat.exists() else 0

    @property
    def state(self):
        return self.ctl.state()["cooling"]


@pytest.fixture
def served(lconnect, devices, ref_map, snap, tmp_path):
    made = []

    def make(source="lconnect"):
        made.append(Served(source, devices, ref_map, snap, tmp_path))
        return made[-1]

    yield make
    for s in made:
        s.out.close()
        s.ctl.close()


def fan_commands(sent):
    return [p for p in sent if p[1] == 0x10]


def pump_codes(sent):
    return [pump_code_of(p) for p in sent if p[1] == 0x21]


def assert_only_the_pump_is_cooled(s):
    beats = s.beats
    sent = s.run(5)
    assert not fan_commands(sent) and pump_codes(sent) == [0] * 5
    assert s.beats == beats
    assert s.state["state"] == "unverified" and "stale fan map" in s.state["error"]
    assert "identity:HS II S1" not in s.state["faults"]


@pytest.mark.parametrize("source", ["lconnect", "snapshot"])
@pytest.mark.parametrize("change", [reorder, rebind, unbind])
def test_refresh_after_the_bindings_moved_stops_every_fan_write_for_good(served, lconnect, source, change):
    s = served(source)
    assert fan_commands(s.run(5)) and s.state["state"] == "ok"
    saved = (lconnect / "slv3" / "config" / "savedDevices.config").read_bytes()
    edit_saved(lconnect, change)
    with contextlib.suppress(inventory.InventoryError):
        s.ctl.refresh_devices()
    assert_only_the_pump_is_cooled(s)
    assert s.state["error"] == CHANGED
    (lconnect / "slv3" / "config" / "savedDevices.config").write_bytes(saved)
    s.ctl.refresh_devices()
    assert_only_the_pump_is_cooled(s)
    assert s.state["error"] == CHANGED


def move_pump_rx(rows):
    row(rows, PUMP).update(rx_type=3, target_rx_type=3)


def move_pump_channel(rows):
    row(rows, PUMP).update(channel=7, target_channel=7)


def move_pump_while_a_fan_group_is_mid_rebind(rows):
    move_pump_rx(rows)
    row(rows, BOTTOM).update(target_rx_type=2)


def unbind_pump(rows):
    row(rows, PUMP).update(bind_to_master=False)


def assert_nothing_is_cooled(s):
    beats = s.beats
    assert s.run(5) == []
    assert s.beats == beats
    assert s.state["state"] == "unverified" and "stale fan map" in s.state["error"]
    assert "identity:HS II S1" in s.state["faults"]


def empty_the_list(rows):
    rows.clear()


def move_pump_while_a_fan_row_is_malformed(rows):
    move_pump_rx(rows)
    del row(rows, BOTTOM)["LedNum"]


@pytest.mark.parametrize("source", ["lconnect", "snapshot"])
@pytest.mark.parametrize("change", [
    move_pump_rx, move_pump_channel, move_pump_while_a_fan_group_is_mid_rebind, unbind_pump,
    empty_the_list, move_pump_while_a_fan_row_is_malformed,
])
def test_refresh_after_the_pump_moved_stops_the_pump_block_for_good(served, lconnect, source, change):
    s = served(source)
    assert pump_codes(s.run(5))
    saved_path = lconnect / "slv3" / "config" / "savedDevices.config"
    saved = saved_path.read_bytes()
    edit_saved(lconnect, change)
    with contextlib.suppress(inventory.InventoryError):
        s.ctl.refresh_devices()
    assert_nothing_is_cooled(s)
    saved_path.write_bytes(saved)
    s.ctl.refresh_devices()
    assert_nothing_is_cooled(s)


@pytest.mark.parametrize("source", ["lconnect", "snapshot"])
@pytest.mark.parametrize("damage, error", [
    (lambda saved: saved[: len(saved) // 2], ValueError),
    (lambda saved: b"5", TypeError),
], ids=["half-written", "not-a-list"])
def test_refresh_of_an_unparseable_saved_list_stops_all_cooling_for_good(served, lconnect, source, damage, error):
    s = served(source)
    assert fan_commands(s.run(5)) and s.state["state"] == "ok"
    saved_path = lconnect / "slv3" / "config" / "savedDevices.config"
    saved = saved_path.read_bytes()
    saved_path.write_bytes(damage(saved))
    with pytest.raises(error) as raised:
        s.ctl.refresh_devices()
    assert_nothing_is_cooled(s)
    message = f"{UNREAD}: {type(raised.value).__name__}: {raised.value}"
    assert s.state["error"] == message
    saved_path.write_bytes(saved)
    s.ctl.refresh_devices()
    assert_nothing_is_cooled(s)
    assert s.state["error"] == message


@pytest.mark.parametrize("source", ["lconnect", "snapshot"])
@pytest.mark.parametrize("change", [reorder, rebind])
def test_a_proven_change_replaces_an_unreadable_list_and_is_kept(served, lconnect, source, change):
    s = served(source)
    s.run(5)
    saved_path = lconnect / "slv3" / "config" / "savedDevices.config"
    saved = saved_path.read_bytes()
    saved_path.write_bytes(saved[: len(saved) // 2])
    with pytest.raises(ValueError):
        s.ctl.refresh_devices()
    assert s.state["error"].startswith(f"{UNREAD}: ValueError: ")
    saved_path.write_bytes(saved)
    edit_saved(lconnect, change)
    with contextlib.suppress(inventory.InventoryError):
        s.ctl.refresh_devices()
    s.run()
    assert s.state["error"] == CHANGED
    saved_path.write_bytes(saved[: len(saved) // 2])
    with pytest.raises(ValueError):
        s.ctl.refresh_devices()
    s.run()
    assert s.state["error"] == CHANGED


def test_a_moved_pump_gets_no_block_when_the_refresh_upload_fails(served, lconnect):
    s = served()
    s.run(5)

    def fail(*a):
        raise OSError("unplugged")

    s.out._upload_device = fail
    edit_saved(lconnect, move_pump_rx)
    with pytest.raises(WirelessUploadError):
        s.ctl.refresh_devices()
    assert_nothing_is_cooled(s)


def test_a_pump_moved_before_the_first_verified_step_is_never_written(served, lconnect):
    s = served()
    edit_saved(lconnect, move_pump_rx)
    s.ctl.refresh_devices()
    assert_nothing_is_cooled(s)


def test_refresh_before_the_first_verified_step_still_cools_the_pump(served, lconnect):
    s = served()
    edit_saved(lconnect, unbind)
    s.ctl.refresh_devices()
    assert pump_codes(s.run(5)) and s.state["state"] == "unverified"


def test_refresh_with_nothing_changed_keeps_writing_and_beating(served):
    s = served()
    s.run(5)
    beats = s.beats
    s.ctl.refresh_devices()
    sent = s.run()
    assert len(fan_commands(sent)) == 3 and pump_codes(sent) == [0]
    assert s.beats == beats + 1 and s.state["state"] == "ok" and s.state["error"] is None


@pytest.mark.parametrize("source", ["lconnect", "snapshot"])
def test_refresh_during_a_rebind_is_reported_and_stops_the_fan_writes(served, lconnect, source):
    s = served(source)
    s.run(5)
    edit_saved(lconnect, lambda rows: row(rows, BOTTOM).update(target_rx_type=3))
    with pytest.raises(inventory.InventoryError, match="mid-rebind") as raised:
        s.ctl.refresh_devices()
    assert_only_the_pump_is_cooled(s)
    assert s.state["error"] == f"{UNREAD}: InventoryError: {raised.value}"


def test_refresh_with_no_registry_to_read_changes_nothing(served, lconnect):
    s = served()
    s.run(5)
    beats = s.beats
    (lconnect / "slv3" / "config" / "savedDevices.config").unlink()
    with pytest.raises(FileNotFoundError):
        s.ctl.refresh_devices()
    assert len(fan_commands(s.run())) == 3 and s.beats == beats + 1 and s.state["state"] == "ok"


def test_the_served_site_refresh_after_a_reorder_stops_the_fan_writes(serve, lconnect, tmp_path, monkeypatch):
    from podle.control import Controller

    beat, seen, run = tmp_path / "beat", {}, Controller.run

    def until(ready):
        end = time.monotonic() + 10
        while not ready():
            assert time.monotonic() < end
            time.sleep(0.05)

    def drive(ctl):
        try:
            until(lambda: beat.exists() and int(beat.read_text() or 0) >= 2)  # empty while it is being rewritten
            edit_saved(lconnect, reorder)
            ctl.refresh_devices()
            until(lambda: ctl.state()["cooling"]["state"] == "unverified")
            seen["state"] = ctl.state()["cooling"]
        finally:
            ctl.engine.stop()

    def run_and_drive(ctl, duration=None, on_ready=None):
        driver = threading.Thread(target=drive, args=(ctl,))

        def ready():
            on_ready()
            driver.start()

        run(ctl, duration=duration, on_ready=ready)
        driver.join(5)

    monkeypatch.setattr(Controller, "run", run_and_drive)
    code, _ = serve("--dry-run", "--registry", "snapshot", *COOL, "--cooling-heartbeat", str(beat), seconds="30")
    assert code == 0 and "stale fan map" in seen["state"]["error"]
    fans = [t for t in seen["state"]["targets"] if t["kind"] == "fans"]
    assert fans and all(t["duty"] is None for t in fans)


def pump_first(rows):
    rows.insert(0, rows.pop(rows.index(row(rows, PUMP))))


def import_inventory():
    inventory.write_snapshot(inventory.build_snapshot(inventory.read_vendor_files()))


@pytest.mark.parametrize("source, reimport", [("lconnect", False), ("snapshot", False), ("snapshot", True)])
def test_a_restart_with_captures_from_another_order_is_refused(serve, lconnect, capsys, source, reimport):
    saved_path = lconnect / "slv3" / "config" / "savedDevices.config"
    saved = saved_path.read_bytes()
    edit_saved(lconnect, pump_first)
    if reimport:
        import_inventory()
    code, made = serve("--dry-run", "--registry", source, *COOL)
    assert code == 1 and made == []
    assert "the bindings changed since the reference captures; restart with a new capture" in capsys.readouterr().err
    saved_path.write_bytes(saved)
    if reimport:
        import_inventory()
    code, made = serve("--dry-run", "--registry", source, *COOL)
    assert code == 0 and len(made) == 1


@pytest.mark.parametrize("change, why", [
    (lambda c: c.pop("topology"), "doesn't record the device order it was taken under"),
    (lambda c: c.update(topology="0" * 64), "restart with a new capture"),
], ids=["no-fingerprint", "another-topology"])
def test_one_capture_that_does_not_fit_refuses_the_run(serve, tmp_path, capsys, change, why):
    body = json.loads(CAPTURES.read_text(encoding="utf-8"))
    change(body["captures"][1])
    path = tmp_path / "captures.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    code, made = serve("--dry-run", "--cooling", "fixed-full", "--fan-reference", str(path))
    assert code == 1 and made == []
    assert why in capsys.readouterr().err


# --- a real run stays locked ------------------------------------------------------------------------

def test_no_map_is_approved_for_real_fans(ref_map):
    assert fr.APPROVED_MAPS == frozenset()
    with pytest.raises(fr.ReferenceError, match="not approved"):
        fr.require_live(ref_map)


def test_an_approval_covers_only_the_captures_it_was_given_for(ref_map, snap, monkeypatch):
    monkeypatch.setattr(fr, "APPROVED_MAPS", frozenset({ref_map.digest}))
    fr.require_live(ref_map)
    other = fr.compare(fr.load_captures(CAPTURES)[:2], snap)
    assert other.groups[0].envelope == ref_map.groups[0].envelope
    with pytest.raises(fr.ReferenceError):
        fr.require_live(other)


def test_the_usb_transport_refuses_every_fan_command(ref_map, snap):
    class Untouchable:
        def write(self, *a, **k):
            pytest.fail("a fan command reached USB")

    t = UsbTransport()
    t._dev = Untouchable()
    cmd = full(ref_map, snap)
    with pytest.raises(PermissionError, match="locked"):
        t.write_fan(cmd.payload, cmd.channel, cmd.rx_type)
    for packet in cmd.fragments():
        with pytest.raises(PermissionError):
            t.write(packet)


# --- `illuminate serve --cooling` ---------------------------------------------------------------------

@pytest.fixture
def serve(monkeypatch):
    from podle import cli
    from podle.outputs.wireless import WirelessOutput

    monkeypatch.setenv("PODLE_LCONNECT_DATA", str(LCONNECT))
    monkeypatch.setattr(UsbTransport, "for_master", lambda *a: pytest.fail("opened the real dongle"))
    made = []

    def output(devices, *a, **k):
        t = DryRunTransport()
        out = stub_encode(WirelessOutput(devices, *a, transport_factory=lambda: t, **{**k, "settle_s": 0.0}))
        out._upload_device = lambda *a: None
        made.append((k["send"], t))
        return out

    monkeypatch.setattr(cli, "WirelessOutput", output)
    for name in [n for n in SIGNALS if n != "clock"]:  # a CI runner has no audio device
        monkeypatch.setitem(SIGNALS, name, lambda name=name: StubSignal(name))

    def run(*extra, profile="cyberpunk", seconds="0.01"):
        return cli.main(["serve", profile, "--port", "0", "--duration", seconds, *extra]), made
    return run


COOL = ("--cooling", "fixed-full", "--fan-reference", str(CAPTURES))


def test_a_real_cooling_run_is_refused_before_anything_opens(serve, capsys):
    code, made = serve(*COOL)
    assert code == 1 and made == []
    assert "not approved for real fans" in capsys.readouterr().err


def test_a_dry_run_holds_everything_at_full_and_beats(serve, tmp_path, monkeypatch, capsys):
    from podle.control import Controller

    states, close = [], Controller.close
    monkeypatch.setattr(Controller, "close", lambda self: (states.append(self.state()["cooling"]), close(self)))
    beat = tmp_path / "beat"
    code, made = serve("--dry-run", *COOL, "--cooling-heartbeat", str(beat), seconds="4")
    assert code == 0
    (send, t), = made
    sent = payloads(t)
    fans = [p for p in sent if p[1] == 0x10]
    assert not send and {p[2:8].hex(":") for p in fans} == {REAR, SIDE, BOTTOM}
    assert all(p[17:21] == b"\xff" * 4 for p in fans)
    codes = [pump_code_of(p) for p in sent if p[1] == 0x21]
    assert codes and set(codes) == {0}
    assert int(beat.read_text()) >= 2
    assert "nothing reaches the fans or pump" in capsys.readouterr().out
    assert states[0]["source"] == "dry-run" and states[0]["mode"] == "fixed-full" and states[0]["cpu"] is None
    json.dumps(states[0])


def test_cooling_is_off_by_default(serve):
    code, ((_, t),) = serve("--dry-run", seconds="1.5")
    assert code == 0 and not [p for p in payloads(t) if p[1] == 0x10]


@pytest.mark.parametrize("extra, why", [
    (("--cooling", "fixed-full", "--dry-run"), "--fan-reference"),
    ((*COOL, "--dry-run", "--no-lcd"), "--no-lcd"),
    ((*COOL, "--preview-only"), "--preview-only"),
    ((*COOL, "--dry-run", "--cooling-replay", "demo"), "--cooling-replay"),
    (("--dry-run", "--fan-reference", str(CAPTURES)), "only apply with --cooling"),
])
def test_flags_that_contradict_cooling_are_refused(serve, capsys, extra, why):
    code, made = serve(*extra)
    assert code == 2 and made == []
    assert why in capsys.readouterr().err


def test_a_profile_that_sets_the_pump_speed_is_refused(serve, capsys):
    code, _ = serve("--dry-run", *COOL, profile=Path(PUMP_AND_STRIMERS).stem)
    assert code == 1 and "pump_code 90" in capsys.readouterr().err


def test_the_simulated_receiver_is_what_the_inventory_says(snap):
    from podle.wireless.status import parse_reply

    page = parse_reply(SimulatedReceiver(snap)(1))
    assert {r.mac for r in page.records} == {b.mac for b in snap.bindings if b.bound}


def test_the_loop_does_not_grow(rig):
    import tracemalloc

    rig.loop._write = lambda fans, pump: None
    tracemalloc.start()
    try:
        rig.run(300)
        gc.collect()
        before = tracemalloc.take_snapshot()
        rig.run(1500)
        gc.collect()
        after = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    # Our package only: a home folder or checkout named podle* would otherwise count the standard library too.
    ours = str(Path(fr.__file__).parents[1])
    grown = sum(s.size_diff for s in after.compare_to(before, "filename") if s.traceback[0].filename.startswith(ours))
    assert grown < 20_000
