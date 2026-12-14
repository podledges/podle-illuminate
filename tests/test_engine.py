import base64
import gc
import json
import tracemalloc
import urllib.request

import numpy as np
import psutil
import pytest

from podle.config import list_profiles, load_profile
from podle.engine import Engine
from podle.outputs.base import Output
from podle.outputs.preview import PreviewOutput
from podle.signals import make_signal
from podle.themes import build_params, load_theme


def make_engine(slug, devices, outputs):
    p = load_profile(slug)
    theme = load_theme(p.theme)
    params = build_params(theme, devices, p.palette, p.params)
    # always include fake_audio so the audio path is exercised too
    signals = [make_signal(n) for n in dict.fromkeys([*p.signals, "fake_audio"])]
    return Engine(devices, theme.render, params, signals, outputs, fps=p.fps)


@pytest.mark.parametrize("slug", list_profiles())
def test_hot_path_does_not_allocate(slug, devices):
    # Preview output with the HTTP server stubbed out: send() still copies into its shared buffer.
    out = PreviewOutput(devices, serve=False)
    out.open()
    try:
        engine = make_engine(slug, devices, [out])
        for i in range(300):  # warm-up: scratch buffers, caches
            engine.tick(i / 30)
        gc.collect()
        tracemalloc.start()
        try:
            before = tracemalloc.take_snapshot()
            for i in range(300, 10_300):
                engine.tick(i / 30)
            gc.collect()
            after = tracemalloc.take_snapshot()
        finally:
            tracemalloc.stop()
    finally:
        out.close()
    ignore = [tracemalloc.Filter(False, tracemalloc.__file__)]
    stats = after.filter_traces(ignore).compare_to(before.filter_traces(ignore), "lineno")
    growth = sum(s.size_diff for s in stats)
    top = "\n".join(str(s) for s in stats[:5])
    assert growth < 4096, f"{slug}: grew {growth} bytes over 10k ticks\n{top}"
    assert engine.ticks == 10_300


def test_rss_is_flat(devices):
    out = PreviewOutput(devices, serve=False)
    engine = make_engine("audio-pulse", devices, [out])
    for i in range(500):
        engine.tick(i / 30)
    rss = psutil.Process().memory_info().rss
    for i in range(500, 20_500):
        engine.tick(i / 30)
    assert psutil.Process().memory_info().rss - rss < 2 * 1024 * 1024


class Recorder(Output):
    def __init__(self, fail_on_send=False):
        self.opened = self.closed = self.sends = 0
        self.fail_on_send = fail_on_send

    def open(self):
        self.opened += 1

    def send(self, frames):
        if self.fail_on_send:
            raise RuntimeError("boom")
        self.sends += 1

    def close(self):
        self.closed += 1


def test_run_opens_and_closes(devices):
    rec = Recorder()
    engine = make_engine("sakura-frost", devices, [rec])
    engine.run(duration=0.3)
    assert rec.opened == 1 and rec.closed == 1
    assert 5 <= rec.sends <= 12  # ~9 at 30 fps


def test_run_closes_outputs_on_error(devices):
    good, bad = Recorder(), Recorder(fail_on_send=True)
    engine = make_engine("sakura-frost", devices, [good, bad])
    with pytest.raises(RuntimeError):
        engine.run(duration=1.0)
    assert good.closed == 1 and bad.closed == 1


def test_preview_serves_layout_and_frames(devices):
    out = PreviewOutput(devices, port=0)
    engine = make_engine("sakura-frost", devices, [out])
    out.open()
    try:
        layout = json.load(urllib.request.urlopen(out.url + "layout", timeout=5))
        assert [d["name"] for d in layout["devices"]] == [d.name for d in devices]
        assert b"EventSource" in urllib.request.urlopen(out.url, timeout=5).read()
        engine.tick(1.0)  # the stream starts with the latest frame
        with urllib.request.urlopen(out.url + "stream", timeout=5) as resp:
            line = resp.readline()
            while not line.startswith(b"data: "):
                line = resp.readline()
        data = np.frombuffer(base64.b64decode(line[6:].strip()), np.uint8)
        assert data.size == 3 * sum(d.led_count for d in devices)
        for entry in layout["devices"]:  # every device lands where the layout says it does
            start, n = entry["offset"] * 3, entry["led_count"]
            np.testing.assert_array_equal(data[start : start + n * 3].reshape(n, 3), engine.frames[entry["name"]])
    finally:
        out.close()
