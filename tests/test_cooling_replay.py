"""Replaying traces through the cooling policy, and the read-only cooling block in `/api/state`.

Replays are pure and the site only reads them: no fake or real transport is involved anywhere.
"""

import json

import pytest

from podle.cooling.replay import (
    MAX_SAMPLES,
    ReplayView,
    config_from_dict,
    demo_trace,
    disabled_state,
    load_trace,
    replay,
)

PUMP = "HS II S1"


def trace(rows, **config):
    return {"name": "t", "config": {"mode": "curve", "pump_curve": True,
                                     "fans": [{"name": "rear fans", "fans": 2, "floor": 204}],
                                     "pump": {"name": PUMP}, **config},
            "samples": rows}


def row(t, cpu=40.0, water=29.0, rpm=1500, pump=3180, **extra):
    r = {"t": float(t), "water": water, "tach": {"rear fans": [rpm, rpm], PUMP: [pump]}, **extra}
    if cpu is not None:
        r["cpu"] = cpu
    return r


def test_the_default_config_is_disabled():
    assert config_from_dict({}).mode == "disabled"
    frames = replay({"samples": [{"t": 0.0}]})
    assert frames[0].decision.state == "disabled" and not frames[0].decision.writes


def test_a_quiet_trace_settles_on_the_curve():
    frames = replay(trace([row(t) for t in range(60)]))
    last = frames[-1].as_dict()
    assert last["state"] == "ok"
    assert [t.get("duty", t.get("code")) for t in last["targets"]] == [204, 90]


def test_a_cpu_that_stops_publishing_faults_through_the_adapter():
    rows = [row(t) for t in range(30)] + [row(t, cpu=None) for t in range(30, 40)]
    frames = replay(trace(rows))
    last = frames[-1].as_dict()
    assert last["state"] == "fault"
    assert last["cpu"] == {"value": None, "age_s": None, "fault": "stale:cpu"}
    assert "stale:cpu" in last["faults"]
    assert [t.get("duty", t.get("code")) for t in last["targets"]] == [255, 0]


def test_a_tach_left_out_keeps_its_old_timestamp_and_goes_stale():
    rows = [row(t) for t in range(30)]
    rows += [{"t": float(t), "cpu": 40.0, "water": 29.0, "tach": {PUMP: [3180]}} for t in range(30, 35)]
    last = replay(trace(rows))[-1].as_dict()
    assert "stale:tach:rear fans" in last["faults"]
    assert last["targets"][0]["age_s"] == pytest.approx(5.0)


def test_an_unverified_target_is_shown_as_no_write():
    rows = [row(t) for t in range(10)] + [row(10, verified=["rear fans"])]
    last = replay(trace(rows))[-1].as_dict()
    assert last["state"] == "unverified"
    assert last["targets"][1]["code"] is None and last["targets"][0]["duty"] == 255


def test_a_reset_row_clears_the_latch_once_inputs_are_clean():
    rows = [row(t) for t in range(5)] + [row(5, owner=False)] + [row(t) for t in range(6, 10)]
    rows.append(row(10, reset=True))
    frames = replay(trace(rows))
    assert frames[8].decision.state == "unverified"
    assert frames[10].decision.state == "warming" and frames[10].decision.faults == ()


def test_traces_are_bounded_and_need_samples():
    with pytest.raises(ValueError):
        replay(trace([]))
    with pytest.raises(ValueError):
        replay(trace([row(0)] * (MAX_SAMPLES + 1)))


def test_demo_trace_spikes_recovers_then_catches_the_silent_sensor():
    frames = replay(demo_trace())
    states = [f.decision.state for f in frames]
    duties = [f.decision.fans["rear fans"] for f in frames]
    assert states[0] == "warming" and states[-1] == "fault"
    assert max(duties) == 255 and min(duties) < 255
    assert all(f.decision.fans["bottom fans"] == 255 for f in frames if f.decision.state == "fault")


def test_a_trace_round_trips_through_a_file(tmp_path):
    path = tmp_path / "trace.json"
    path.write_text(json.dumps(trace([row(t) for t in range(5)])), encoding="utf-8")
    assert replay(load_trace(path))[-1].decision.state == "ok"


def test_nonfinite_trace_values_serialize_as_null(tmp_path):
    path = tmp_path / "nan.json"
    rows = [row(t) for t in range(3)]
    rows[2].update({"water": float("nan"), "cpu": float("inf")})
    rows[2]["tach"]["rear fans"] = [float("nan"), float("inf")]
    path.write_text(json.dumps(trace(rows)), encoding="utf-8")  # holds bare NaN/Infinity, as json.loads accepts
    now = [0.0]
    view = ReplayView(load_trace(path), clock=lambda: now[0])
    now[0] = 2.0
    got = view.as_dict()
    json.dumps(got, allow_nan=False)
    assert got["water"]["value"] is None
    assert got["cpu"]["value"] is None
    assert [t for t in got["targets"] if t["name"] == "rear fans"][0]["rpm"] == [None, None]


def test_a_cpu_the_trace_never_supplied_is_missing_not_invented():
    rows = [row(0, cpu=None), row(1, cpu=None), row(2, cpu=50.0), row(3, cpu=None)]
    frames = replay(trace(rows))
    assert [f.cpu_fault for f in frames[:2]] == ["missing:cpu", "missing:cpu"]
    assert all(f.sample.cpu is None for f in frames[:2])
    assert frames[2].cpu_fault is None and frames[2].sample.cpu.value == 50.0


def test_a_fixed_full_trace_without_a_cpu_does_not_fault():
    rows = [row(t) for t in range(5)]
    for r in rows:
        del r["cpu"]
    frames = replay(trace(rows, mode="fixed-full"))
    assert frames[-1].decision.state == "ok" and frames[-1].decision.faults == ()
    assert frames[-1].cpu_fault == "missing:cpu"  # still shown, just not a fault in this mode


def test_the_view_loops_over_the_frames_by_elapsed_time():
    now = [100.0]
    view = ReplayView(trace([row(t) for t in range(10)]), clock=lambda: now[0])
    assert view.as_dict()["index"] == 0
    now[0] += 3.5
    assert view.as_dict()["index"] == 3
    now[0] += 10
    got = view.as_dict()
    assert got["index"] == 3 and got["source"] == "replay" and got["length"] == 10


def test_api_state_reports_cooling_disabled_by_default(devices):
    from podle.control import Controller

    ctl = Controller(devices)
    assert ctl.state()["cooling"] == disabled_state() == {"source": "none", "state": "disabled"}


def test_api_state_reports_a_replay_without_attaching_it_to_any_output(devices):
    from podle.control import Controller

    ctl = Controller(devices)
    ctl.cooling = ReplayView(demo_trace())
    got = ctl.state()["cooling"]
    assert got["source"] == "replay" and {t["name"] for t in got["targets"]} >= {"rear fans", PUMP}
    assert ctl.cooling not in ctl.engine.outputs
    json.dumps(got)  # the site serves it as JSON


def test_serve_with_a_cooling_replay_opens_no_wireless_output(monkeypatch, tmp_path):
    from podle import cli

    seen = {}
    path = tmp_path / "trace.json"
    path.write_text(json.dumps(trace([row(t) for t in range(5)])), encoding="utf-8")

    from podle import control

    original = control.Controller.run

    def run(self, duration=None, on_ready=None):
        seen["outputs"] = [type(o).__name__ for o in self.engine.outputs]
        seen["cooling"] = self.state()["cooling"]["source"]
        return original(self, duration=0.01, on_ready=None)

    monkeypatch.setattr(control.Controller, "run", run)
    assert cli.main(["serve", "sakura", "--preview-only", "--cooling-replay", str(path), "--port", "0"]) == 0
    assert seen == {"outputs": ["PreviewOutput"], "cooling": "replay"}


@pytest.mark.parametrize("bad", [
    {"samples": [{"cpu": 40}]},  # no t
    {"samples": [{"t": "soon"}]},
    {"samples": [{"t": 0, "tach": {"rear fans": 1500}}]},
    {"config": {"mode": "curve", "fans": [{"fans": 2}]}, "samples": [{"t": 0}]},
    {"config": "curve", "samples": [{"t": 0}]},
])
def test_a_malformed_trace_is_a_value_error(bad):
    with pytest.raises(ValueError):
        replay(bad)


def test_serve_refuses_a_malformed_trace_file_cleanly(tmp_path, capsys):
    from podle import cli

    path = tmp_path / "bad.json"
    path.write_text('{"samples": [{"cpu": 40}]}', encoding="utf-8")
    assert cli.main(["serve", "sakura", "--preview-only", "--cooling-replay", str(path), "--port", "0"]) == 1
    assert "malformed cooling trace" in capsys.readouterr().err
