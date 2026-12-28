"""The voice agents' feed, against a fake podoodles daemon that sends what an observer is promised:
`welcome`, `persona` and `voice_level`, and nothing else."""

import json
import socket
import threading
import time

import pytest
from websockets.sync.server import serve

from podle.signals import voice
from podle.signals.voice import HOLD_S, STALE_S, VoiceFeed


class FakeDaemon:
    def __init__(self, port=0):
        self.hellos, self.sockets = [], []
        self.server = serve(self._client, "127.0.0.1", port)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _client(self, ws):
        self.hellos.append(json.loads(ws.recv()))
        ws.send(json.dumps({"type": "welcome", "persona": "podoodle", "audio": {}}))
        self.sockets.append(ws)
        for _ in ws:
            pass

    def send(self, **packet):
        self.sockets[-1].send(json.dumps(packet))

    def close(self):
        self.server.shutdown()
        for ws in self.sockets:
            ws.close()


def until(check, seconds=5.0):
    end = time.time() + seconds
    while not check() and time.time() < end:
        time.sleep(0.01)
    assert check()


@pytest.fixture
def daemon():
    d = FakeDaemon()
    yield d
    d.close()


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(voice, "RETRY_S", 0.05)


def test_follows_her_voice_and_says_hello_as_an_observer(daemon):
    sig = VoiceFeed(f"ws://127.0.0.1:{daemon.port}")
    values = sig.read()
    sig.start()
    try:
        until(lambda: sig.connected)
        assert daemon.hellos == [{"type": "hello", "device": "podle-illuminate", "caps": ["observer"]}]
        assert sig.status() == {"state": "idle", "persona": "Podoodle", "error": None}
        daemon.send(type="persona", name="liann", display_name="Liann")
        daemon.send(type="voice_level", level=0.6)
        until(lambda: values["voice.speaking"] == 1.0)
        assert sig.status()["state"] == "speaking" and sig.status()["persona"] == "Liann"
        daemon.send(type="voice_level", level=0)
        until(lambda: values["voice"] == 0.0)
        assert values["voice.speaking"] == 1.0  # a pause, not yet the end
        until(lambda: values["voice.speaking"] == 0.0)
        assert sig.read() is values and set(values) == {"voice", "voice.speaking"}
    finally:
        sig.stop()


def test_a_dropped_connection_is_idle_and_it_reconnects(daemon):
    sig = VoiceFeed(f"ws://127.0.0.1:{daemon.port}")
    sig.start()
    try:
        until(lambda: sig.connected)
        daemon.send(type="voice_level", level=0.9)
        until(lambda: sig.values["voice.speaking"] == 1.0)
        daemon.close()
        until(lambda: sig.values["voice.speaking"] == 0.0, HOLD_S / 2)  # at once, not after the hold
        assert sig.status()["state"] == "offline"
        again = FakeDaemon(daemon.port)
        try:
            until(lambda: sig.connected)
            assert sig.status()["error"] is None
        finally:
            again.close()
    finally:
        sig.stop()


def test_no_daemon_is_harmless():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    sig = VoiceFeed(f"ws://127.0.0.1:{port}")
    sig.start()
    until(lambda: sig.error)
    assert sig.values == {"voice": 0.0, "voice.speaking": 0.0} and sig.status()["state"] == "offline"
    started = time.time()
    sig.stop()
    assert time.time() - started < 3 and sig._thread is None


def test_idle_and_speaking_come_from_the_levels_alone():
    now = [0.0]
    sig = VoiceFeed(clock=lambda: now[0])
    sig.feed({"type": "voice_level", "level": 0.01})  # the hiss before a word
    assert sig.values["voice.speaking"] == 0.0
    sig.feed({"type": "voice_level", "level": 0.5})
    now[0] = STALE_S + 0.01  # packets just stop, with no closing 0
    sig.tick()
    assert sig.values == {"voice": 0.0, "voice.speaking": 1.0}
    now[0] = HOLD_S + 0.01
    sig.tick()
    assert sig.values["voice.speaking"] == 0.0


@pytest.mark.parametrize("packet", [
    {"type": "speaking", "state": "start"}, {},
    {"type": "voice_level"}, {"type": "voice_level", "level": "loud"},
    {"type": "voice_level", "level": True}, {"type": "voice_level", "level": float("nan")},
])
def test_anything_else_is_ignored(packet):
    sig = VoiceFeed()
    sig.feed(packet)
    assert sig.values == {"voice": 0.0, "voice.speaking": 0.0}


def test_levels_are_clamped():
    sig = VoiceFeed()
    sig.feed({"type": "voice_level", "level": 7})
    assert sig.values["voice"] == 1.0


def test_it_leaves_a_daemon_that_takes_it_for_a_robot(daemon):
    """An older podoodles would route her voice to us instead of the speakers."""
    sig = VoiceFeed(f"ws://127.0.0.1:{daemon.port}")
    sig.start()
    try:
        until(lambda: sig.connected)
        daemon.send(type="audio_out", epoch=1, seq=1, pcm="AAAA")
        until(lambda: sig.status()["state"] == "outdated")
        time.sleep(0.3)  # several ordinary retries
        assert len(daemon.hellos) == 1 and "update it" in sig.status()["error"]
    finally:
        sig.stop()
