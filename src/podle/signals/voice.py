"""When the voice agents (Podoodle and Liann) speak, from the podoodles daemon's observer feed.

Publishes `voice` (how loud she is right now, 0..1) and `voice.speaking` (1 while she speaks, held
through short pauses so a gap between sentences does not count as an end).

The feed is podoodles' hardware WebSocket. We say hello as an `observer` and are sent only
`welcome`, `persona` and `voice_level`: about 20 levels a second while she is audible, one closing 0,
then nothing until she speaks again. Never any audio or words. No daemon, a dropped connection and a
quiet feed all mean the same here: nobody is speaking. It keeps trying to connect.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Callable

from podle.signals.base import Signal

URL = "ws://127.0.0.1:8770"  # the daemon runs in WSL; Windows reaches it on loopback
HELLO = {"type": "hello", "device": "podle-illuminate", "caps": ["observer"]}
AUDIBLE = 0.03  # a level above this is her voice, not the tail of a sound
HOLD_S = 1.5  # a pause this long ends "speaking"; every change costs a wireless upload
STALE_S = 0.3  # levels come every 50 ms; without one for this long she is not being heard
RETRY_S = 3.0
# Only a robot is sent these. A daemon from before observers takes us for one and may play her voice
# to us instead of the speakers, so we leave at once and look again only now and then.
ROBOT_ONLY = frozenset({"audio_out", "audio_stop", "camera", "mic", "face", "led", "servo"})
OUTDATED_RETRY_S = 60.0
TICK_S = 0.05


class OutdatedDaemon(ConnectionError):
    pass


class VoiceFeed(Signal):
    name = "voice"

    def __init__(self, url: str = URL, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__()
        self.values.update({"voice": 0.0, "voice.speaking": 0.0})
        self.url = url
        self.persona = ""
        self.error = ""
        self.connected = False
        self._outdated = False
        self._clock = clock
        self._last_level = self._last_heard = float("-inf")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        try:
            import websockets.sync.client  # noqa: F401
        except ImportError as e:
            raise RuntimeError("voice needs the websockets package: pip install -e .") from e
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="podle-voice", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            self._thread = None

    def status(self) -> dict:
        """`state`: "offline" (no daemon; it keeps trying), "outdated", "idle" or "speaking", and who is active."""
        state = "outdated" if self._outdated else "offline"
        if self.connected:
            state = "speaking" if self.values["voice.speaking"] else "idle"
        return {"state": state, "persona": self.persona or None, "error": self.error or None}

    # -- packets -----------------------------------------------------------------------
    def feed(self, packet: dict) -> None:
        """Take one packet: one of the three an observer is promised. A robot's packets make us leave."""
        kind = packet.get("type")
        if kind == "voice_level":
            level = packet.get("level")
            if isinstance(level, bool) or not isinstance(level, (int, float)) or level != level:
                return
            now = self._clock()
            self.values["voice"] = min(max(float(level), 0.0), 1.0)
            self._last_level = now
            if level > AUDIBLE:
                self._last_heard = now
                self.values["voice.speaking"] = 1.0
        elif kind == "welcome":
            self.persona = str(packet.get("persona") or "").capitalize()
        elif kind == "persona":
            self.persona = str(packet.get("display_name") or packet.get("name") or "")
        elif kind in ROBOT_ONLY:
            raise OutdatedDaemon("podoodles is too old for this: update it to one that knows observers")
        elif kind == "error":
            raise ConnectionError(str(packet.get("message") or "refused"))

    def tick(self) -> None:
        """Let time pass: no levels means silence, and a long enough silence ends "speaking"."""
        now = self._clock()
        if now - self._last_level > STALE_S:
            self.values["voice"] = 0.0
        if now - self._last_heard > HOLD_S:
            self.values["voice.speaking"] = 0.0

    def _idle(self) -> None:
        self.connected = False
        self._last_level = self._last_heard = float("-inf")
        self.values["voice"] = self.values["voice.speaking"] = 0.0

    # -- connection thread -------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            wait = RETRY_S
            try:
                self._listen()
            except OutdatedDaemon as e:
                self.error, self._outdated, wait = str(e), True, OUTDATED_RETRY_S
            except Exception as e:  # not running, restarted, refused us: idle, and try again
                self.error = str(e) or type(e).__name__
            finally:
                self._idle()
            self._stop.wait(wait)

    def _listen(self) -> None:
        from websockets.exceptions import ConnectionClosed
        from websockets.sync.client import connect

        with connect(self.url, proxy=None, open_timeout=2.0, close_timeout=0.5, max_size=1 << 16) as ws:
            ws.send(json.dumps(HELLO))
            while not self._stop.is_set():
                try:
                    raw = ws.recv(timeout=TICK_S)
                except TimeoutError:
                    self.tick()
                    continue
                except ConnectionClosed as e:
                    raise ConnectionError("the voice daemon closed the connection") from e
                try:
                    packet = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(packet, dict):
                    self.feed(packet)
                    if packet.get("type") == "welcome":
                        self.connected, self._outdated, self.error = True, False, ""
                self.tick()
