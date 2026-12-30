"""Exercise restart through the real CLI and loopback API, never the dongle."""

import io
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
from contextlib import contextmanager
import threading
import time
from urllib.request import Request, urlopen

import pytest

Image = pytest.importorskip("PIL.Image")

ROOT = Path(__file__).resolve().parents[1]
SIDE = "69F1BC42741E1666"


def make_home(path):
    path.mkdir()
    for name in ("devices.toml", "apps.toml"):
        shutil.copy(ROOT / name, path)
    shutil.copytree(ROOT / "profiles", path / "profiles")
    return path


@contextmanager
def launch(home, *args):
    stop = home / "test-stop"
    stop.unlink(missing_ok=True)
    env = dict(os.environ, PODLE_HOME=str(home), PYTHONPATH=str(ROOT / "src"))
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "podle.cli", "serve", *args,
         "--preview-only", "--port", "0", "--duration", "30", "--stop-file", str(stop)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    lines = queue.Queue()
    def read_lines():
        for line in proc.stdout:
            lines.put(line)

    reader = threading.Thread(target=read_lines, daemon=True)
    reader.start()
    try:
        seen = []
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=0.1)
            except queue.Empty:
                if proc.poll() is not None and not reader.is_alive():
                    break
                continue
            seen.append(line)
            if line.startswith("control site -> "):
                yield line.split()[3]
                return
        raise AssertionError("server did not start: " + "".join(seen))
    finally:
        if proc.poll() is None:
            stop.touch()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        reader.join(timeout=2)
        proc.stdout.close()
        if seen and any(line.startswith("control site -> ") for line in seen):
            assert proc.returncode == 0
            assert any(line.startswith("stopped after ") for line in list(lines.queue))


def api(url, path, data=None, content_type="application/json"):
    body = json.dumps(data).encode() if isinstance(data, dict) else data
    with urlopen(Request(url + "/api/" + path, body, {"Content-Type": content_type}), timeout=4) as response:
        return json.load(response)


def screen(url):
    return next(row for row in api(url, "state")["screens"]["screens"] if row["serial"] == SIDE)


def until_frame(url):
    deadline = time.monotonic() + 4
    while True:
        state = screen(url)
        if state["frames"] or time.monotonic() >= deadline:
            return state
        time.sleep(0.02)


@pytest.fixture
def real_run(monkeypatch):
    """`serve` as a real run, in process, with every USB write stood in for."""
    from podle.outputs import tl_lcd
    from podle.serve import SiteServer
    from test_serve import dry_wireless

    monkeypatch.setattr("podle.cli.WirelessOutput", dry_wireless)
    monkeypatch.setattr(tl_lcd, "UsbScreenTransport", tl_lcd.DryRunScreenTransport)
    start = SiteServer.start
    urls = queue.Queue()

    def started(site):
        start(site)
        urls.put(site.url.rstrip("/"))

    monkeypatch.setattr(SiteServer, "start", started)

    @contextmanager
    def run(home, *args):
        from podle.cli import main

        stop = home / "test-stop"
        stop.unlink(missing_ok=True)
        monkeypatch.setenv("PODLE_HOME", str(home))
        codes = []
        argv = ["serve", *args, "--port", "0", "--duration", "30", "--stop-file", str(stop)]
        server = threading.Thread(target=lambda: codes.append(main(argv)), daemon=True)
        server.start()
        try:
            yield urls.get(timeout=12)
        finally:
            stop.touch()
            server.join(10)
        assert codes == [0]

    return run


def test_same_home_replays_picture_and_theme(tmp_path, real_run):
    home = make_home(tmp_path / "original")
    alternate = make_home(tmp_path / "alternate")
    png = io.BytesIO()
    Image.new("RGB", (160, 160), "red").save(png, "PNG")
    with real_run(home, "cyberpunk", "--screens") as url:
        picture = api(url, "screens/upload?name=test.png", png.getvalue(), "image/png")["picture"]["id"]
        api(url, "screens", {"serials": [SIDE], "image": picture,
                            "placement": {"x": 0.1, "zoom": 1.3, "rotate": 90}})
        api(url, "screens", {"serials": [SIDE], "mode": "photo"})
        api(url, "profile", {"slug": "sakura"})
        api(url, "react", {"mode": "off"})
        api(url, "masters", {"brightness": 0.4, "speed": 0.7})
        assert until_frame(url)["frames"] >= 1
    with real_run(home) as url:
        state = api(url, "state")
        assert state["profile"] == "sakura"
        assert state["react"]["mode"] == "off"
        assert state["masters"]["brightness"] == state["masters"]["speed"] == 1
        restored = until_frame(url)
        assert restored["mode"] == "photo" and restored["frames"] >= 1
        assert restored["image"] == picture
        assert restored["placement"] == {"x": 0.1, "y": 0, "zoom": 1.3, "rotate": 90}
        api(url, "screens", {"mode": "off"})
    with real_run(home) as url:
        assert screen(url)["mode"] == "off"
        assert screen(url)["image"] == picture
    with real_run(alternate, "sakura", "--screens") as url:
        assert api(url, "state")["screens"]
    with real_run(alternate) as url:
        assert api(url, "state")["screens"] is None


def test_damaged_picks_never_block_off_or_get_destroyed(tmp_path, real_run):
    from urllib.error import HTTPError

    home = make_home(tmp_path / "original")
    picks = home / "state/screen-images/picks.json"
    png = io.BytesIO()
    Image.new("RGB", (160, 160), "red").save(png, "PNG")
    with real_run(home, "sakura", "--screens") as url:
        picture = api(url, "screens/upload?name=test.png", png.getvalue(), "image/png")["picture"]["id"]
        api(url, "screens", {"serials": [SIDE], "image": picture})
        api(url, "screens", {"serials": [SIDE], "mode": "photo"})
        picks.write_text("{broken")
        with pytest.raises(HTTPError) as unsaved:
            api(url, "screens", {"mode": "off"})
        assert unsaved.value.code == 400 and "applied but not saved" in json.load(unsaved.value)["error"]
        assert screen(url)["mode"] == "off"
    with real_run(home) as url:
        assert api(url, "state")["profile"] == "sakura"
        assert screen(url)["mode"] == "off"
    assert picks.read_text() == "{broken"


def test_preview_cannot_change_what_the_real_launch_restores(tmp_path):
    from podle.launch import LaunchStore
    from podle.screens.library import ScreenLibrary

    home = make_home(tmp_path / "original")
    live = LaunchStore(home)
    live.save("neon-runner")
    before = live.path.read_bytes()
    lib = ScreenLibrary(home / "state/screen-images")
    png = io.BytesIO()
    Image.new("RGB", (160, 160), "red").save(png, "PNG")
    picture = lib.add(png.getvalue())["id"]
    lib.update({SIDE: "off"})
    saved = (lib.root / "picks.json").read_bytes()
    with launch(home, "--screens") as url:
        assert api(url, "state")["profile"] == "neon-runner"
        api(url, "profile", {"slug": "sakura"})
        api(url, "screens", {"serials": [SIDE], "image": picture})
        api(url, "screens", {"serials": [SIDE], "mode": "photo"})
        assert until_frame(url)["mode"] == "photo"
    with launch(home) as url:
        assert api(url, "state")["profile"] == "neon-runner"
        assert screen(url)["mode"] == "off" and screen(url)["image"] is None
    assert live.path.read_bytes() == before
    assert (lib.root / "picks.json").read_bytes() == saved


def test_launch_record_replace_failure_and_future_schema_are_non_destructive(tmp_path, monkeypatch):
    from podle.launch import LaunchStore

    store = LaunchStore(tmp_path)
    store.save("neon-runner")
    good = store.path.read_bytes()

    def no_replace(*args):
        raise PermissionError("private path")

    monkeypatch.setattr("podle.launch.os.replace", no_replace)
    with pytest.raises(ValueError, match="applied live but launch settings could not be saved") as failed:
        store.save("sakura")
    assert "private path" not in str(failed.value)
    assert store.path.read_bytes() == good
    assert list(store.path.parent.iterdir()) == [store.path]
    store.path.write_text('{"version":2}')
    fresh = LaunchStore(tmp_path)
    with pytest.raises(ValueError, match="unsupported schema"):
        fresh.read()
    with pytest.raises(ValueError, match="could not be saved"):
        fresh.save("sakura")
    assert store.path.read_text() == '{"version":2}'


def test_startup_failure_cannot_replace_a_live_seed(monkeypatch):
    import socket

    from podle.cli import main
    from podle.launch import LaunchStore
    from test_serve import dry_wireless

    store = LaunchStore()
    store.save("neon-runner")
    before = store.path.read_bytes()

    def fails(*args, **kwargs):
        wireless = dry_wireless(*args, **kwargs)

        def upload():
            raise RuntimeError("partial initial upload")

        wireless.upload_current = upload
        return wireless

    monkeypatch.setattr("podle.cli.WirelessOutput", fails)
    assert main(["serve", "sakura", "--port", "0"]) == 1
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        port = str(occupied.getsockname()[1])
        assert main(["check-launch", "--host", "127.0.0.1", "--port", port]) == 1
        assert main(["serve", "sakura", "--port", port]) == 1
    assert main(["serve", "missing", "--port", "0"]) == 1
    assert store.path.read_bytes() == before


def test_first_wireless_loop_uses_saved_palette_and_never_starts_audio(monkeypatch):
    from podle.cli import main
    from podle.config import profiles_dir
    from podle.control import Controller
    from podle.launch import LaunchStore
    from test_serve import dry_wireless, stub_signals

    store = LaunchStore()
    store.save("cyberpunk")
    profile = profiles_dir() / "cyberpunk.toml"
    profile.write_text(profile.read_text().replace("[palette]", '[palette]\ntest_resume = "#123456"'))
    signals, first = [], []
    original_init = Controller.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, make_signal=stub_signals(signals), **kwargs)

    def capture(devices, theme, render, params, **kwargs):
        wireless = dry_wireless(devices, theme, render, params, **kwargs)
        original_upload = wireless.upload_current

        def upload():
            first.append((theme.__name__, tuple(params["palette"]["test_resume"]), kwargs["watch"]))
            original_upload()

        wireless.upload_current = upload
        return wireless

    monkeypatch.setattr(Controller, "__init__", init)
    monkeypatch.setattr("podle.cli.WirelessOutput", capture)
    assert main(["serve", "--duration", "0.01", "--port", "0"]) == 0
    assert len(first) == 1
    theme, color, watch = first[0]
    assert theme.endswith(".glacier_aurora") and not watch
    assert color == pytest.approx((0x12, 0x34, 0x56))
    assert not any(getattr(signal, "name", "") in {"audio", "fake_audio", "app_audio", "voice"} for signal in signals)