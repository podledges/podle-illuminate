"""`illuminate inventory import`, the snapshot it writes, and the registry source both startup and Refresh read.

The fixture under `tests/fixtures/lconnect-2026-12-15/` is L-Connect's saved state on this PC after the
2026-12-15 re-binding, cut down to the files the import reads (effect indices dropped; the MACs are
the ones `devices.toml` already names).
"""

import gzip
import json
import shutil
from pathlib import Path

import pytest

from podle.cli import main
from podle.wireless import inventory, registry

FIXTURE = Path(__file__).parent / "fixtures" / "lconnect-2026-12-15"
REAR, SIDE, BOTTOM = "c5:94:53:62:32:e1", "32:d6:ee:72:ab:3c", "78:f3:ae:72:ab:3c"
GPU, ATX, PUMP = "4c:48:ef:72:ab:e1", "81:fc:13:50:6c:e1", "12:0e:e4:e5:66:e1"


@pytest.fixture
def vendor(tmp_path):
    """A writable copy of the fixture, standing in for L-Connect's ProgramData folder."""
    root = tmp_path / "lconnect"
    shutil.copytree(FIXTURE, root)
    return root


def saved_rows(root):
    return json.loads((root / "slv3/config/savedDevices.config").read_text(encoding="utf-8-sig"))


def write_rows(root, body):
    (root / "slv3/config/savedDevices.config").write_text(json.dumps(body), encoding="utf-8-sig")


def tree_bytes(root):
    return {p.relative_to(root): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def snapshot(root=FIXTURE):
    return inventory.build_snapshot(inventory.read_vendor_files(root))


# --- what the import reads -----------------------------------------------------------------

def test_the_import_keeps_every_binding_in_l_connects_saved_order():
    snap = snapshot()
    assert [b.mac for b in snap.bindings] == [GPU, REAR, SIDE, PUMP, BOTTOM, ATX]
    assert all(b.bound and b.master_mac == "d6:13:7e:72:ab:3c" and b.channel == 8 for b in snap.bindings)
    assert {b.mac: b.rx_type for b in snap.bindings} == {GPU: 4, REAR: 5, SIDE: 7, PUMP: 8, BOTTOM: 10, ATX: 9}
    assert {b.mac: b.kind for b in snap.bindings} == {
        GPU: "strimer", REAR: "fans", SIDE: "fans", PUMP: "pump", BOTTOM: "fans", ATX: "strimer",
    }
    assert {b.mac: b.dev_type for b in snap.bindings} == {GPU: 3, REAR: 0, SIDE: 0, PUMP: 11, BOTTOM: 0, ATX: 2}


def test_per_fan_screen_and_reverse_flags_are_cut_to_the_fans_that_exist():
    by = {b.mac: b for b in snapshot().bindings}
    assert by[REAR].fans == 2 and by[REAR].lcd == (True, False) and by[REAR].reverse == (False, False)
    assert by[SIDE].fans == 2 and by[SIDE].lcd == (True, True) and by[SIDE].reverse == (True, True)
    assert by[BOTTOM].fans == 3 and by[BOTTOM].lcd == (False,) * 3 and by[BOTTOM].reverse == (True,) * 3
    # L-Connect pads every row's per-fan arrays to four; a Strimer or the pump has no fans at all.
    for mac in (GPU, ATX, PUMP):
        assert by[mac].fans == 0 and by[mac].lcd == () and by[mac].reverse == ()


def test_the_slot_indices_l_connect_saved_disagree_and_the_snapshot_keeps_them_all():
    """The fan-speed command addresses a group by slot, and slot 0 means unbind. The three fan groups'
    saved `salveIndex` is 0/0/5 while their sort order says 2/3/6 and the saved order 2/3/5, so no
    single source can be trusted, and the snapshot records every one of them instead of picking."""
    fans = [b for b in snapshot().bindings if b.kind == "fans"]
    assert [b.mac for b in fans] == [REAR, SIDE, BOTTOM]
    assert [b.slot.salve_index for b in fans] == [0, 0, 5]
    assert [b.slot.sort_index for b in fans] == [2, 3, 6]
    assert [b.slot.saved_position for b in fans] == [2, 3, 5]
    # BindingSet.Config puts the 24-pin Strimer before the bottom fans, the reverse of the saved array.
    assert [b.slot.binding_set_position for b in fans] == [2, 3, 6]
    by = {b.mac: b for b in snapshot().bindings}
    assert by[ATX].slot.saved_position == 6 and by[ATX].slot.binding_set_position == 5
    assert by[ATX].slot.salve_index == by[BOTTOM].slot.salve_index == 5  # two devices, one saved index


def test_speed_limits_come_from_l_connects_device_settings():
    by = {b.mac: b for b in snapshot().bindings}
    assert by[BOTTOM].max_rpm == 2300  # the reverse-blade bottom group, not the old group's 2600
    assert by[REAR].max_rpm == by[SIDE].max_rpm == 1900
    assert by[PUMP].max_rpm == 3200 and by[PUMP].settings_type == 11
    assert by[GPU].max_rpm is None and by[ATX].max_rpm is None
    # Saved readings are kept as evidence only.
    assert by[BOTTOM].saved_rpm == (1694, 1678, 1684, 0) and by[PUMP].saved_rpm == (0, 0, 0, 3180)


def test_the_snapshot_records_a_digest_of_every_source_file():
    snap = snapshot()
    assert set(snap.sources) == {"savedDevices", "BindingSet", "LcdInfo", "fanSettings", "pumpSettings"}
    saved = (FIXTURE / "slv3/config/savedDevices.config").read_bytes()
    assert snap.sources["savedDevices"].sha256 == inventory.sha256(saved)
    assert snap.sources["savedDevices"].bytes == len(saved)


def test_the_registry_the_wireless_output_drives_is_the_same_from_either_source(tmp_path):
    path = inventory.write_snapshot(snapshot(), tmp_path / "state" / "inventory.json")
    live = registry.LConnectRegistry(FIXTURE / "slv3/config/savedDevices.config").load()
    from_snapshot = registry.SnapshotRegistry(path, lconnect=FIXTURE).load()
    assert live == from_snapshot
    assert from_snapshot[SIDE] == registry.RfDevice(SIDE, "d6:13:7e:72:ab:3c", 8, 7, 52, "", True, 2, (True, True))


# --- refusing what isn't one consistent topology -------------------------------------------

@pytest.mark.parametrize("change, message", [
    (lambda rows: rows["$values"].append(dict(rows["$values"][0])), "listed twice"),
    (lambda rows: rows["$values"][1].update(target_rx_type=6), "mid-rebind"),
    (lambda rows: rows["$values"][1].update(target_channel=9), "mid-rebind"),
    (lambda rows: rows["$values"][1].update(channel=9, target_channel=9), "several masters or channels"),
    (lambda rows: rows["$values"][2].update(rx_type=5, target_rx_type=5), "share rx 5"),
    (lambda rows: rows["$values"][1].update(mac_addr="AAAAAAAA"), "mac_addr says 00:00:00:00:00:00"),
    (lambda rows: rows["$values"][1].update(MacStr="not-a-mac"), "is not a MAC address"),
    (lambda rows: rows["$values"][1].pop("channel"), "has no channel"),
    (lambda rows: rows.update({"$values": []}), "lists no devices"),
])
def test_an_inconsistent_registry_is_refused(vendor, change, message):
    rows = saved_rows(vendor)
    change(rows)
    write_rows(vendor, rows)
    with pytest.raises(ValueError, match=message):
        snapshot(vendor)


def test_an_unbound_device_may_point_anywhere(vendor):
    """Only bound devices have to agree on one master; an unbound leftover is reported, not refused."""
    rows = saved_rows(vendor)
    rows["$values"][1].update(BindStatus=0, channel=3, target_channel=4, rx_type=5)
    write_rows(vendor, rows)
    assert not {b.mac: b for b in snapshot(vendor).bindings}[REAR].bound


def test_two_current_fan_settings_files_are_refused_rather_than_guessed_between(vendor):
    src = next((vendor / "device").glob("*/fan.0"))
    twin = vendor / "device" / "0000" / src.name
    twin.parent.mkdir()
    shutil.copy(src, twin)
    with pytest.raises(inventory.InventoryError, match="can't tell which is current"):
        snapshot(vendor)


def test_a_gzip_bomb_in_the_settings_folder_is_skipped(vendor):
    bomb = vendor / "device" / "bomb" / "x.0"
    bomb.parent.mkdir()
    bomb.write_bytes(gzip.compress(b"0" * (inventory.MAX_INFLATED_BYTES + 10)))
    files = inventory.read_vendor_files(vendor)
    assert any("bomb/x.0" in note for note in files.notes)
    assert files.fan_settings is not None


def test_a_vendor_file_too_large_to_be_one_is_refused(vendor):
    (vendor / "slv3/config/savedDevices.config").write_bytes(b" " * (registry.MAX_FILE_BYTES + 1))
    with pytest.raises(ValueError, match="larger than"):
        snapshot(vendor)


# --- writing and reading the snapshot --------------------------------------------------------

def test_the_snapshot_round_trips_and_checks_its_own_digest(tmp_path):
    snap = snapshot()
    path = inventory.write_snapshot(snap, tmp_path / "inventory.json")
    assert inventory.load_snapshot(path) == snap and snap.digest
    body = json.loads(path.read_text())
    body["bindings"][1]["rx_type"] = 6
    path.write_text(json.dumps(body))
    with pytest.raises(inventory.InventoryError, match="digest"):
        inventory.load_snapshot(path)


def test_a_snapshot_from_another_schema_is_refused(tmp_path):
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps({"schema": 99}))
    with pytest.raises(inventory.InventoryError, match="schema 99"):
        inventory.load_snapshot(path)


def test_a_failed_write_leaves_the_old_snapshot_whole(tmp_path, monkeypatch):
    path = inventory.write_snapshot(snapshot(), tmp_path / "inventory.json")
    before = path.read_bytes()

    def boom(*a):
        raise OSError("disk full")

    monkeypatch.setattr(inventory.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        inventory.write_snapshot(snapshot(), path)
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["inventory.json"]  # no temp file left behind


def test_the_snapshot_is_never_written_into_l_connects_folder(vendor, monkeypatch):
    monkeypatch.setenv("PODLE_LCONNECT_DATA", str(vendor))
    with pytest.raises(inventory.InventoryError, match="L-Connect's data folder"):
        inventory.write_snapshot(snapshot(vendor), vendor / "slv3" / "inventory.json")


# --- the snapshot as the run's registry source ---------------------------------------------

def test_a_snapshot_l_connect_has_moved_away_from_is_refused_with_what_moved(vendor, tmp_path):
    path = inventory.write_snapshot(snapshot(vendor), tmp_path / "inventory.json")
    rows = saved_rows(vendor)
    rows["$values"][4].update(LedNum=52)  # bottom fans re-bound as something else
    write_rows(vendor, rows)
    with pytest.raises(inventory.InventoryError, match=f"changed since the inventory import.*{BOTTOM}: led_num 78 -> 52"):
        registry.SnapshotRegistry(path, lconnect=vendor).load()


def test_l_connect_re_saving_its_readings_does_not_stale_the_snapshot(vendor, tmp_path):
    path = inventory.write_snapshot(snapshot(vendor), tmp_path / "inventory.json")
    rows = saved_rows(vendor)
    rows["$values"][1]["Speeds"] = {"$values": [900, 901, 0, 0]}
    rows["$values"][1]["PWMS"] = {"$values": [120, 120, 120, 120]}
    write_rows(vendor, rows)
    assert registry.SnapshotRegistry(path, lconnect=vendor).load()[REAR].led_num == 52


def test_an_edit_to_a_fan_curve_or_an_unreadable_settings_file_does_not_stale_the_snapshot(vendor, tmp_path):
    """No binding moved, so the fan labels still hold: only a binding's identity may stale the snapshot."""
    import dataclasses

    snap = snapshot(vendor)
    bindings = tuple(
        dataclasses.replace(b, max_rpm=1800, settings_type=0) if b.mac == BOTTOM else b for b in snap.bindings
    )
    edited = dataclasses.replace(snap, bindings=bindings, digest="")
    edited = dataclasses.replace(edited, digest=inventory._digest(edited.body()))
    path = inventory.write_snapshot(edited, tmp_path / "inventory.json")
    assert registry.SnapshotRegistry(path, lconnect=vendor).load()[BOTTOM].led_num == 78
    path = inventory.write_snapshot(snap, tmp_path / "inventory.json")
    (vendor / "device/ctl/fan.0").write_bytes(b"half written")
    assert snapshot(vendor).bindings != snap.bindings  # the settings really did drop out of the live import
    assert registry.SnapshotRegistry(path, lconnect=vendor).load()[BOTTOM].led_num == 78


def test_a_changed_rx_type_stales_the_snapshot(vendor, tmp_path):
    path = inventory.write_snapshot(snapshot(vendor), tmp_path / "inventory.json")
    rows = saved_rows(vendor)
    rows["$values"][4].update(rx_type=6, target_rx_type=6)
    write_rows(vendor, rows)
    with pytest.raises(inventory.InventoryError, match=f"{BOTTOM}: rx_type 10 -> 6"):
        registry.SnapshotRegistry(path, lconnect=vendor).load()


def test_the_snapshot_stands_alone_once_l_connects_files_are_gone(vendor, tmp_path):
    path = inventory.write_snapshot(snapshot(vendor), tmp_path / "inventory.json")
    shutil.rmtree(vendor)
    assert len(registry.SnapshotRegistry(path, lconnect=vendor).load()) == 6


def test_a_missing_snapshot_never_falls_back_to_l_connect(tmp_path):
    with pytest.raises(FileNotFoundError, match="illuminate inventory import"):
        registry.SnapshotRegistry(tmp_path / "nope.json", lconnect=FIXTURE).load()


def test_startup_and_refresh_read_the_same_selected_source(devices, vendor, tmp_path):
    """Whatever source a run starts from, its Refresh re-reads that one: never L-Connect behind a snapshot's back."""
    from podle.outputs.wireless import WirelessOutput

    path = inventory.write_snapshot(snapshot(vendor), tmp_path / "inventory.json")
    reads = []

    class Counting(registry.SnapshotRegistry):
        def load(self):
            reads.append(self.path)
            return super().load()

    out = WirelessOutput(devices, None, None, {}, registry_source=Counting(path, lconnect=vendor))
    assert reads == [path] and not out.unavailable
    _, report = out.prepare_refresh()
    assert reads == [path, path]
    assert report == {"restored": [], "lost": {}, "changed": {}, "unknown": []}


def test_the_default_source_is_l_connects_live_file(devices, monkeypatch, vendor):
    monkeypatch.setenv("PODLE_LCONNECT_DATA", str(vendor))
    from podle.outputs.wireless import WirelessOutput

    out = WirelessOutput(devices, None, None, {})
    assert out.registry_source.name == "lconnect" and not out.unavailable


def test_an_unknown_source_name_is_refused():
    with pytest.raises(ValueError, match="unknown registry source"):
        registry.select("usb")


# --- the CLI ----------------------------------------------------------------------------------

def test_inventory_import_writes_once_and_reports_nothing_to_do_after(vendor, tmp_path, capsys):
    target = tmp_path / "state" / "inventory.json"
    before = tree_bytes(vendor)
    assert main(["inventory", "import", "--from", str(vendor), "--to", str(target)]) == 0
    assert "new snapshot: 6 devices" in capsys.readouterr().out
    first = target.read_bytes()
    assert main(["inventory", "import", "--from", str(vendor), "--to", str(target)]) == 0
    assert "already up to date" in capsys.readouterr().out
    assert target.read_bytes() == first
    assert tree_bytes(vendor) == before  # L-Connect's files are only ever read


def test_inventory_import_shows_the_diff_and_dry_run_writes_nothing(vendor, tmp_path, capsys):
    target = tmp_path / "inventory.json"
    main(["inventory", "import", "--from", str(vendor), "--to", str(target)])
    first = target.read_bytes()
    rows = saved_rows(vendor)
    del rows["$values"][0]
    write_rows(vendor, rows)
    capsys.readouterr()
    assert main(["inventory", "import", "--from", str(vendor), "--to", str(target), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"removed {GPU}" in out and "nothing written" in out
    assert target.read_bytes() == first
    assert main(["inventory", "import", "--from", str(vendor), "--to", str(target)]) == 0
    assert "check which fan answers" in capsys.readouterr().out
    assert len(inventory.load_snapshot(target).bindings) == 5


def test_inventory_import_refuses_an_inconsistent_registry_and_keeps_the_old_snapshot(vendor, tmp_path, capsys):
    target = tmp_path / "inventory.json"
    main(["inventory", "import", "--from", str(vendor), "--to", str(target)])
    first = target.read_bytes()
    rows = saved_rows(vendor)
    rows["$values"][1].update(target_rx_type=6)
    write_rows(vendor, rows)
    assert main(["inventory", "import", "--from", str(vendor), "--to", str(target)]) == 1
    assert "mid-rebind" in capsys.readouterr().err
    assert target.read_bytes() == first


def test_inventory_show_lists_the_snapshot(tmp_path, capsys):
    target = inventory.write_snapshot(snapshot(), tmp_path / "inventory.json")
    assert main(["inventory", "show", "--path", str(target)]) == 0
    out = capsys.readouterr().out
    assert f"#5 {BOTTOM}  fans" in out and "max 2300 rpm" in out and "reverse yyy" in out
    assert main(["inventory", "show", "--path", str(target), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["digest"] == inventory.load_snapshot(target).digest
