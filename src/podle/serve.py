"""HTTP server for `illuminate serve`: the control site, its JSON API, and the live frame stream.

Grows out of the preview server (`podle.outputs.preview`): same stdlib server and SSE stream, plus
the static site from `podle.web` and a small API. Local-only for now; the PIN and LAN access are #10.

    GET  /                 the site (podle/web/index.html)
    GET  /site.css         built styles (see web/)
    GET  /api/profiles     every profile with its rendered palette ({name: "#RRGGBB"}), for the tiles
    GET  /api/state        active profile, live colours, masters, wireless status
    POST /api/profile      {"slug": "sakura-frost"}
    POST /api/masters      {"brightness": 0.6, "speed": 1.5, "groups": {"fans": 0.8}}
    POST /api/palette      {"slug": "sakura-frost", "colors": {"cyan": "#FF0000"}}  (preview; writes nothing)
    POST /api/save         {"slug": "sakura-frost"}  (writes only that profile's [palette] colours)
    GET  /layout, /stream  device layout and live frames (as in the preview)
"""

from __future__ import annotations

import json
import threading
from importlib import resources

from podle.config import list_profiles, load_profile, rgb_to_hex
from podle.control import Controller
from podle.outputs.preview import PreviewOutput, _Handler, _Server
from podle.themes import load_theme

MAX_BODY = 4096
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/site.css": ("site.css", "text/css; charset=utf-8")}


def profile_summaries(active: str | None) -> list[dict]:
    out = []
    for slug in list_profiles():
        try:
            p = load_profile(slug)
            theme = load_theme(p.theme)
            palette = dict(getattr(theme, "PALETTE", {}))
            palette.update({k: rgb_to_hex(v) for k, v in p.palette.items()})
            out.append({
                "slug": slug, "name": p.name, "theme": p.theme, "signals": p.signals,
                "reactions": [r.get("type") for r in p.reactions], "lcd": bool(p.lcd),
                "palette": palette, "active": slug == active,
            })
        except Exception as e:  # a broken profile shouldn't break the list
            out.append({"slug": slug, "name": slug, "error": str(e), "palette": {}, "active": slug == active})
    return out


class SiteServer:
    def __init__(self, controller: Controller, preview: PreviewOutput, host: str = "127.0.0.1", port: int = 8765):
        self.controller, self.preview = controller, preview
        self.host, self.port = host, port
        self._server: _SiteHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        port = self._server.server_address[1] if self._server else self.port
        return f"http://{self.host}:{port}/"

    def open(self) -> None:
        self._server = _SiteHTTPServer((self.host, self.port), _SiteHandler)
        self._server.preview = self.preview
        self._server.controller = self.controller
        port = self._server.server_address[1]
        self._server.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self._thread = threading.Thread(target=self._server.serve_forever, name="podle-site", daemon=True)
        self._thread.start()

    def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)


class _SiteHTTPServer(_Server):
    controller: Controller
    allowed_hosts: set[str]


class _SiteHandler(_Handler):
    server: _SiteHTTPServer

    def do_GET(self):
        if not self._trusted():
            return
        path = self.path.split("?", 1)[0]
        ctl = self.server.controller
        if path in STATIC:
            name, ctype = STATIC[path]
            self._reply(200, ctype, resources.files("podle.web").joinpath(name).read_bytes())
        elif path == "/api/profiles":
            self._json(200, profile_summaries(ctl.profile.slug if ctl.profile else None))
        elif path == "/api/state":
            self._json(200, ctl.state())
        elif path == "/layout":
            self._reply(200, "application/json", self.server.preview._layout)
        elif path == "/stream":
            self._stream()
        else:
            self._reply(404, "text/plain", b"not found")

    def do_POST(self):
        if not self._trusted():
            return
        path = self.path.split("?", 1)[0]
        ctl = self.server.controller
        try:
            body = self._body()
            if path == "/api/profile":
                ctl.switch(str(body["slug"]))
            elif path == "/api/masters":
                kw = {k: body[k] for k in ("brightness", "speed", "groups") if k in body}
                if "groups" in kw and not isinstance(kw["groups"], dict):
                    raise ValueError("groups must be an object")
                ctl.set_masters(**kw)
            elif path == "/api/palette":
                slug = body.get("slug")
                colors = body.get("colors")
                if not isinstance(slug, str) or not slug:
                    raise ValueError("slug is required")
                if not isinstance(colors, dict) or not colors:
                    raise ValueError("colors must be an object of colour name to #RRGGBB")
                ctl.set_palette(slug, colors)
            elif path == "/api/save":
                slug = body.get("slug")
                if not isinstance(slug, str) or not slug:
                    raise ValueError("slug is required")
                ctl.save_palette(slug)
            else:
                return self._reply(404, "text/plain", b"not found")
        except (KeyError, ValueError, TypeError, FileNotFoundError) as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:  # e.g. a signal failed to start
            return self._json(500, {"error": f"{type(e).__name__}: {e}"})
        self._json(200, ctl.state())

    def _trusted(self) -> bool:
        """Only this PC, and only pages served by us (blocks DNS rebinding and cross-site POSTs)."""
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        allowed = self.server.allowed_hosts
        if host not in allowed or (origin is not None and origin.removeprefix("http://") not in allowed):
            self._reply(403, "text/plain", b"forbidden")
            return False
        return True

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("request too large")
        data = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _json(self, code: int, obj) -> None:
        self._reply(code, "application/json", json.dumps(obj).encode())
