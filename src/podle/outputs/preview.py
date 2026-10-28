"""Browser preview: a tiny local HTTP server that streams frames to a page over server-sent events.

send() copies frames into one preallocated buffer under a lock and wakes the streaming threads.
Encoding (base64) happens on the HTTP threads, never in the engine's hot path.
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources

import numpy as np

from podle.config import Device
from podle.outputs.base import Output


class PreviewOutput(Output):
    name = "preview"

    def __init__(self, devices: list[Device], host: str = "127.0.0.1", port: int = 8765, serve: bool = True):
        self.host, self.port, self.serve = host, port, serve
        total = sum(d.led_count for d in devices)
        self._buf = np.zeros(total * 3, np.uint8)
        self._views: dict[str, np.ndarray] = {}
        layout, offset = [], 0
        for d in devices:
            self._views[d.name] = self._buf[offset * 3 : (offset + d.led_count) * 3].reshape(d.led_count, 3)
            layout.append(
                {
                    "name": d.name,
                    "mac": d.mac,
                    "kind": d.kind,
                    "role": d.role,
                    "offset": offset,
                    "led_count": d.led_count,
                    "segments": d.segments,
                    "per_segment": d.per_segment,
                }
            )
            offset += d.led_count
        self._layout = json.dumps({"devices": layout}).encode()
        self._cond = threading.Condition()
        self._frame_id = 0
        self._closed = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        port = self._server.server_address[1] if self._server else self.port
        return f"http://{self.host}:{port}/"

    def open(self) -> None:
        self._closed = False
        if not self.serve:
            return
        self._server = _Server((self.host, self.port), _Handler)
        self._server.preview = self
        self._thread = threading.Thread(target=self._server.serve_forever, name="preview-http", daemon=True)
        self._thread.start()

    def send(self, frames: dict[str, np.ndarray]) -> None:
        with self._cond:
            views = self._views
            for name, frame in frames.items():
                np.copyto(views[name], frame)
            self._frame_id += 1
            self._cond.notify_all()

    def wait_frame(self, last_id: int, timeout: float) -> tuple[int, bytes] | None:
        """Block (on an HTTP thread) until a frame newer than last_id. None on timeout or close."""
        with self._cond:
            if not self._cond.wait_for(lambda: self._closed or self._frame_id != last_id, timeout):
                return None
            if self._closed:
                return None
            return self._frame_id, self._buf.tobytes()

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows, reuse would let two previews share a port silently
    preview: PreviewOutput


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, format, *args):  # keep the console quiet
        pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            body = resources.files("podle.outputs").joinpath("preview.html").read_bytes()
            self._reply(200, "text/html; charset=utf-8", body)
        elif path == "/layout":
            self._reply(200, "application/json", self.server.preview._layout)
        elif path == "/stream":
            self._stream()
        else:
            self._reply(404, "text/plain", b"not found")

    def _reply(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _stream(self) -> None:
        preview = self.server.preview
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last = -1
        try:
            while not preview.closed:
                got = preview.wait_frame(last, timeout=1.0)
                if got is None:
                    self.wfile.write(b": ping\n\n")
                else:
                    last, data = got
                    self.wfile.write(b"data: " + base64.b64encode(data) + b"\n\n")
                self.wfile.flush()
        except (ConnectionError, OSError):
            pass  # browser tab closed
