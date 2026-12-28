"""Fan reference comparator and dry-run fan-duty encoder. Nothing here opens USB or can send.

`tests/fixtures/fan-reference/synthetic.json` is SYNTHETIC: three captures built from the
2026-12-15 inventory fixture's routes with the plan's candidate slots 2/3/5. It exercises the
comparator; it proves nothing about the real fans. Each test mutates it one way and expects a refusal.
"""

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from podle.cooling import fan_reference as fr
from podle.cooling.fan_reference import FanDuty, encode_dry_run
from podle.wireless import inventory
from podle.wireless.transport import check_effect_packet

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures"
CAPTURES = FIXTURES / "fan-reference" / "synthetic.json"
REAR, SIDE, BOTTOM = "c5:94:53:62:32:e1", "32:d6:ee:72:ab:3c", "78:f3:ae:72:ab:3c"
SLOTS = {REAR: 2, SIDE: 3, BOTTOM: 5}


@pytest.fixture(scope="module")
def snap():
    return inventory.build_snapshot(inventory.read_vendor_files(FIXTURES / "lconnect-2026-12-15"))


@pytest.fixture
def caps():
    return fr.load_captures(CAPTURES)


def with_packets(caps, i, packets):
    return caps[:i] + (replace(caps[i], packets=tuple(packets)),) + caps[i + 1 :]


def fan_fragment_indexes(cap, mac):
    """Indexes of the four USB fragments of `mac`'s fan command in a capture."""
    want = bytes.fromhex(mac.replace(":", ""))
    for i, p in enumerate(cap.packets):
        if p[0] == 0x10 and p[1] == 0 and p[4:6] == b"\x12\x10" and p[6:12] == want:
            return [i, i + 1, i + 2, i + 3]
    raise AssertionError(f"no fan command for {mac}")


def patch_rf(caps, i, mac, rf_byte, value):
    """Set RF byte `rf_byte` of `mac`'s fan command in capture `i`."""
    pk = list(caps[i].packets)
    idx = fan_fragment_indexes(caps[i], mac)
    frag, off = divmod(rf_byte, 60)
    p = bytearray(pk[idx[frag]])
    p[4 + off] = value
    pk[idx[frag]] = bytes(p)
    return with_packets(caps, i, pk)


# --- the comparator accepts consistent captures -------------------------------------------


def test_consistent_captures_prove_one_envelope_per_fan_group(snap, caps):
    ref = fr.compare(caps, snap)
    assert {g.mac: g.envelope.slot for g in ref.groups} == SLOTS
    assert ref.group(REAR).duties == (181, 204, 255)
    assert ref.group(BOTTOM).duties == (188, 204, 255)
    assert all(g.writes == 3 for g in ref.groups)
    assert ref.topology == "af0872a1805aebbd67814110ac60eff36178b59b5f9bf271fce61b7b3fe2cd03"
    for g in ref.groups:
        b = next(b for b in snap.bindings if b.mac == g.mac)
        assert (g.envelope.channel, g.envelope.rx_type) == (b.channel, b.rx_type)


def test_other_rf_commands_and_the_master_query_are_ignored(caps):
    writes = fr.frame(caps[0])
    assert [w.payload[1] for w in writes] == [0x20, 0x10, 0x10, 0x10, 0x21]


@pytest.mark.parametrize("i", [0, 1, 2])
def test_a_capture_taken_under_another_topology_is_refused(snap, caps, i):
    mixed = caps[:i] + (replace(caps[i], topology="0" * 64),) + caps[i + 1 :]
    with pytest.raises(fr.StaleMapError, match="restart with a new capture"):
        fr.compare(mixed, snap)


# --- one-bit route and slot changes are refused ----------------------------------------------


@pytest.mark.parametrize("rf_byte, what", [
    (16, "slot"), (14, "rx"), (15, "channel"), (2, "device MAC"), (13, "master MAC"), (30, "reserved"),
])
@pytest.mark.parametrize("bit", [0, 7])
def test_a_one_bit_change_in_any_envelope_byte_is_refused(snap, caps, rf_byte, what, bit):
    cap = caps[1]
    idx = fan_fragment_indexes(cap, SIDE)
    frag, off = divmod(rf_byte, 60)
    pk = list(cap.packets)
    p = bytearray(pk[idx[frag]])
    p[4 + off] ^= 1 << bit
    pk[idx[frag]] = bytes(p)
    with pytest.raises(fr.ReferenceError):
        fr.compare(with_packets(caps, 1, pk), snap)


def test_a_slot_that_moves_between_restarts_is_named(snap, caps):
    with pytest.raises(fr.ReferenceError, match="envelope differs .* at slot"):
        fr.compare(patch_rf(caps, 2, BOTTOM, 16, 6), snap)


@pytest.mark.parametrize("usb_byte, bit", [(2, 0), (3, 0), (3, 7)])
def test_a_one_bit_change_in_the_usb_route_is_refused(snap, caps, usb_byte, bit):
    pk = list(caps[2].packets)
    for i in fan_fragment_indexes(caps[2], REAR):  # the whole payload, so it still frames
        p = bytearray(pk[i])
        p[usb_byte] ^= 1 << bit
        pk[i] = bytes(p)
    with pytest.raises(fr.ReferenceError, match="route"):
        fr.compare(with_packets(caps, 2, pk), snap)


def test_slot_zero_unbinds_and_is_refused(snap, caps):
    with pytest.raises(fr.ReferenceError, match="slot 0 means unbind"):
        fr.compare(patch_rf(caps, 0, REAR, 16, 0), snap)


def test_two_groups_on_one_slot_are_refused(snap, caps):
    for i in range(len(caps)):
        caps = patch_rf(caps, i, SIDE, 16, SLOTS[REAR])
    with pytest.raises(fr.ReferenceError, match="share slot 2"):
        fr.compare(caps, snap)


def test_a_route_the_inventory_does_not_have_is_refused(snap, caps):
    for i in range(len(caps)):
        caps = patch_rf(caps, i, REAR, 14, 6)  # rx 6 consistently, but the inventory says 5
    with pytest.raises(fr.ReferenceError, match="is not the inventory's"):
        fr.compare(caps, snap)


# --- duties -----------------------------------------------------------------------------------


@pytest.mark.parametrize("duty", [0, 6])
def test_forbidden_duties_in_a_capture_are_refused(snap, caps, duty):
    for pos in range(17, 21):
        caps = patch_rf(caps, 0, SIDE, pos, duty)
    with pytest.raises(fr.ReferenceError, match=f"duty {duty} is forbidden"):
        fr.compare(caps, snap)


@pytest.mark.parametrize("pos", [17, 18, 19, 20])
def test_mixed_duties_are_refused(snap, caps, pos):
    with pytest.raises(fr.ReferenceError, match="mixed duties"):
        fr.compare(patch_rf(caps, 1, BOTTOM, pos, 254), snap)


def test_a_group_seen_at_only_one_duty_is_not_proven(snap, caps):
    for i in range(len(caps)):
        for pos in range(17, 21):
            caps = patch_rf(caps, i, REAR, pos, 255)
    with pytest.raises(fr.ReferenceError, match="seen only at duty"):
        fr.compare(caps, snap)


# --- coverage ------------------------------------------------------------------------------


def test_one_capture_is_not_enough(snap, caps):
    with pytest.raises(fr.ReferenceError, match="at least 2"):
        fr.compare(caps[:1], snap)


def test_a_capture_missing_a_group_is_refused(snap, caps):
    pk = [p for i, p in enumerate(caps[1].packets) if i not in fan_fragment_indexes(caps[1], BOTTOM)]
    with pytest.raises(fr.ReferenceError, match=f"no fan command for {BOTTOM}"):
        fr.compare(with_packets(caps, 1, pk), snap)


def test_a_fan_command_to_a_device_that_is_not_a_fan_group_is_refused(snap, caps):
    pk = list(caps[2].packets)
    extra = [bytearray(pk[i]) for i in fan_fragment_indexes(caps[2], REAR)]
    extra[0][6:12] = bytes.fromhex("120ee4e566e1")  # the pump's MAC
    with pytest.raises(fr.ReferenceError, match="not a bound fan group"):
        fr.compare(with_packets(caps, 2, pk + [bytes(p) for p in extra]), snap)


def test_duplicate_capture_names_are_refused(snap, caps):
    with pytest.raises(fr.ReferenceError, match="unique"):
        fr.compare((caps[0], caps[0]), snap)


# --- fragment injection -----------------------------------------------------------------------


def test_a_fragment_injected_inside_a_payload_is_refused(snap, caps):
    pk = list(caps[0].packets)
    i = fan_fragment_indexes(caps[0], SIDE)[1]
    pk.insert(i + 1, pk[i])  # a repeated seq 1 inside the payload
    with pytest.raises(fr.FragmentError, match="fragment 1 where 2 was due"):
        fr.compare(with_packets(caps, 0, pk), snap)


def test_another_command_inside_a_payload_is_refused(snap, caps):
    pk = list(caps[0].packets)
    i = fan_fragment_indexes(caps[0], SIDE)[2]
    pk.insert(i, bytes([0x11, 8]) + bytes(62))
    with pytest.raises(fr.FragmentError, match="inside an RF payload"):
        fr.compare(with_packets(caps, 0, pk), snap)


def test_a_fragment_from_another_route_spliced_in_is_refused(snap, caps):
    pk = list(caps[0].packets)
    side, bottom = fan_fragment_indexes(caps[0], SIDE), fan_fragment_indexes(caps[0], BOTTOM)
    pk[side[3]] = pk[bottom[3]]  # bottom's last fragment in place of side's
    with pytest.raises(fr.FragmentError, match="route .* changed inside a payload"):
        fr.compare(with_packets(caps, 0, pk), snap)


@pytest.mark.parametrize("cut", ["drop-first", "drop-last", "reorder"])
def test_missing_or_reordered_fragments_are_refused(snap, caps, cut):
    pk = list(caps[1].packets)
    idx = fan_fragment_indexes(caps[1], REAR)
    if cut == "drop-first":
        del pk[idx[0]]
    elif cut == "drop-last":
        pk = pk[: idx[3]]
    else:
        pk[idx[1]], pk[idx[2]] = pk[idx[2]], pk[idx[1]]
    with pytest.raises(fr.FragmentError):
        fr.compare(with_packets(caps, 1, pk), snap)


@pytest.mark.parametrize("length", [63, 65])
def test_a_short_or_long_usb_write_is_refused(snap, caps, length):
    pk = list(caps[0].packets)
    pk[0] = pk[0][:length] if length < 64 else pk[0] + b"\0"
    with pytest.raises(fr.FragmentError, match=f"{length} bytes"):
        fr.compare(with_packets(caps, 0, pk), snap)


# --- stale slot map ---------------------------------------------------------------------------


@pytest.mark.parametrize("change", [
    lambda b: replace(b, rx_type=b.rx_type + 1, target_rx_type=b.rx_type + 1),
    lambda b: replace(b, bound=not b.bound),
    lambda b: replace(b, dev_type=10),
])
def test_any_rebinding_makes_the_map_stale(snap, caps, change):
    ref = fr.compare(caps, snap)
    gpu = snap.bindings[0]  # the GPU Strimer: not a fan, but it counts towards every fan's slot
    moved = replace(snap, bindings=(change(gpu),) + snap.bindings[1:])
    with pytest.raises(fr.StaleMapError):
        encode_dry_run(ref, moved, REAR, FanDuty(255))


@pytest.mark.parametrize("change", [
    lambda b: replace(b, led_num=b.led_num + 1),
    lambda b: replace(b, lcd=tuple(not x for x in b.lcd)),
    lambda b: replace(b, reverse=tuple(not x for x in b.reverse)),
    lambda b: replace(b, slot=replace(b.slot, salve_index=b.slot.salve_index + 1)),
    lambda b: replace(b, slot=replace(b.slot, sort_index=b.slot.sort_index + 1)),
    lambda b: replace(b, slot=replace(b.slot, binding_set_position=(b.slot.binding_set_position or 0) + 1)),
    lambda b: replace(b, slot=replace(b.slot, binding_set_sort=(b.slot.binding_set_sort or 0) + 1)),
])
def test_any_identity_or_slot_evidence_change_makes_the_map_stale(snap, caps, change):
    ref = fr.compare(caps, snap)
    moved = replace(snap, bindings=tuple(change(b) if b.mac == REAR else b for b in snap.bindings))
    with pytest.raises(fr.StaleMapError):
        encode_dry_run(ref, moved, REAR, FanDuty(255))


def test_reordering_the_bindings_makes_the_map_stale(snap, caps):
    ref = fr.compare(caps, snap)
    b = snap.bindings
    swapped = replace(snap, bindings=b[:4] + (b[5], b[4]))  # the 24-pin before bottom, as BindingSet.Config has it
    with pytest.raises(fr.StaleMapError):
        encode_dry_run(ref, swapped, BOTTOM, FanDuty(255))


def test_saved_readings_do_not_make_the_map_stale(snap, caps):
    ref = fr.compare(caps, snap)
    resaved = replace(snap, bindings=tuple(replace(b, saved_pwm=(1, 2, 3, 4)) for b in snap.bindings))
    encode_dry_run(ref, resaved, REAR, FanDuty(255))


# --- the dry-run encoder ---------------------------------------------------------------------


@pytest.mark.parametrize("mac", [REAR, SIDE, BOTTOM])
def test_full_speed_matches_the_reference_capture_byte_for_byte(snap, caps, mac):
    ref = fr.compare(caps, snap)
    cmd = encode_dry_run(ref, snap, mac, FanDuty(255))
    full = caps[1]  # "restart-2-duty-255"
    assert cmd.fragments() == tuple(full.packets[i] for i in fan_fragment_indexes(full, mac))
    assert cmd.payload[16] == SLOTS[mac] and cmd.payload[17:21] == b"\xff" * 4


def test_an_encoded_duty_differs_from_the_envelope_only_in_the_duty_bytes(snap, caps):
    ref = fr.compare(caps, snap)
    cmd = encode_dry_run(ref, snap, SIDE, FanDuty(230))
    template = ref.group(SIDE).envelope.template
    assert [i for i in range(240) if cmd.payload[i] != template[i]] == [17, 18, 19, 20]


@pytest.mark.parametrize("counts, err", [(0, ValueError), (6, ValueError), (256, ValueError), (-1, ValueError),
                                         (255.0, TypeError), (True, TypeError), ("255", TypeError)])
def test_the_typed_duty_refuses_zero_six_and_non_counts(counts, err):
    with pytest.raises(err):
        FanDuty(counts)


def test_the_encoder_takes_only_a_typed_duty(snap, caps):
    ref = fr.compare(caps, snap)
    with pytest.raises(TypeError, match="FanDuty"):
        encode_dry_run(ref, snap, REAR, 255)


def test_the_encoder_refuses_a_group_without_a_proven_reference(snap, caps):
    ref = fr.compare(caps, snap)
    with pytest.raises(fr.ReferenceError, match="no proven reference"):
        encode_dry_run(ref, snap, "12:0e:e4:e5:66:e1", FanDuty(255))


@pytest.mark.parametrize("rf_byte", [16, 14, 15, 7, 13, 21, 239])
def test_validation_refuses_any_byte_outside_the_duties(snap, caps, rf_byte):
    ref = fr.compare(caps, snap)
    cmd = encode_dry_run(ref, snap, REAR, FanDuty(204))
    p = bytearray(cmd.payload)
    p[rf_byte] ^= 1
    with pytest.raises(fr.ReferenceError):
        fr.validate(bytes(p), cmd.channel, cmd.rx_type, ref.group(REAR))
    with pytest.raises(fr.ReferenceError, match="USB"):
        fr.validate(cmd.payload, cmd.channel, cmd.rx_type ^ 1, ref.group(REAR))


# --- unreachable from any live transport ----------------------------------------------------


def test_the_transport_guard_refuses_every_fan_command(snap, caps):
    ref = fr.compare(caps, snap)
    for mac in SLOTS:
        first = encode_dry_run(ref, snap, mac, FanDuty(255)).fragments()[0]
        with pytest.raises(PermissionError, match="0x12 0x10"):
            check_effect_packet(first)


def test_a_dry_run_command_has_no_way_to_send_itself(snap, caps):
    cmd = encode_dry_run(fr.compare(caps, snap), snap, REAR, FanDuty(255))
    public = {n for n in dir(cmd) if not n.startswith("_")}
    assert public == {"group", "duty", "topology", "channel", "rx_type", "payload", "fragments"}


def test_the_encoder_module_loads_no_transport_usb_or_output_code():
    """Python's own loader is the oracle: direct, `from x import y` and transitive imports all land in sys.modules."""
    code = (
        "import sys, podle.cooling.fan_reference\n"
        "bad = [m for m in sys.modules if any(t in m for t in ('transport', 'usb', 'outputs', 'tl_lcd'))]\n"
        "print(bad)\n"
        "sys.exit(1 if bad else 0)\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), *sys.path])}
    r = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True, env=env, cwd=ROOT)
    assert r.returncode == 0, r.stdout + r.stderr


# --- capture files ---------------------------------------------------------------------------


@pytest.mark.parametrize("body, match", [
    ("not json", "not readable"),
    ('{"schema": 2, "captures": []}', "schema 1"),
    ('{"schema": 1, "captures": [{"name": "a", "packets": ["zz"]}]}', "malformed"),
    ('{"schema": 1, "captures": [{"packets": []}]}', "malformed"),
    ('{"schema": true, "captures": []}', "schema 1"),
    ('{"schema": 1, "captures": [{"name": null, "packets": []}]}', "non-empty name"),
    ('{"schema": 1, "captures": [{"name": "", "packets": []}]}', "non-empty name"),
    ('{"schema": 1, "captures": [{"name": "a", "packets": "00"}]}', "no packet list"),
    ('{"schema": 1, "captures": [{"name": "a", "packets": []}]}', "doesn't record the device order.*capture again"),
    ('{"schema": 1, "captures": [{"name": "a", "packets": [], "topology": null}]}', "malformed: topology"),
    ('{"schema": 1, "captures": [{"name": "a", "packets": [], "topology": "abc"}]}', "malformed: topology"),
])
def test_bad_capture_files_are_refused(tmp_path, body, match):
    p = tmp_path / "c.json"
    p.write_text(body, encoding="utf-8")
    with pytest.raises(fr.ReferenceError, match=match):
        fr.load_captures(p)


def test_a_non_utf8_capture_file_is_refused(tmp_path):
    p = tmp_path / "c.json"
    p.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(fr.ReferenceError, match="not readable"):
        fr.load_captures(p)


def test_a_short_payload_or_a_non_byte_route_is_refused(snap, caps):
    ref = fr.compare(caps, snap)
    cmd = encode_dry_run(ref, snap, REAR, FanDuty(204))
    g = ref.group(REAR)
    with pytest.raises(fr.ReferenceError, match="240 bytes"):
        fr.validate(cmd.payload[:21], cmd.channel, cmd.rx_type, g)
    for bad in (256, -1, True, "1"):
        with pytest.raises(fr.ReferenceError, match="not a byte"):
            fr.validate(cmd.payload, bad, cmd.rx_type, g)
        with pytest.raises(fr.ReferenceError, match="not a byte"):
            fr.validate(cmd.payload, cmd.channel, bad, g)
