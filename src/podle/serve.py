"""HTTP server for `illuminate serve`: the control site, its JSON API, and the live frame stream.

Grows out of the preview server (`podle.outputs.preview`): same stdlib server and SSE stream, plus
the static site from `podle.web` and a small API.

    GET  /                 the site (podle/web/index.html)
    GET  /site.css         built styles (see web/)
    GET  /api/profiles     every profile with its rendered palette ({name: "#RRGGBB"}), for the tiles
    GET  /api/state        active profile, live colours, power, masters, light switches, fans, wireless status,
                           read-only cooling replay or dry run (docs/cooling.md), selectable profile slugs;
                           "react" says what is heard ("audio", "voice") to loopback clients only, here and
                           in every POST's answer
    POST /api/profile      {"slug": "sakura"}
    POST /api/react        {"mode": "off"|"music"|"voice"}  what the lights react to, on any profile (docs/reactivity.md)
    POST /api/power        {"on": false}  black out / restore, keeping masters as they are
    POST /api/masters      {"brightness": 0.6, "speed": 1.5, "groups": {"fans": 0.8}}
    POST /api/lights       {"group": "strimer", "on": false} or {"device": "gpu-strimer", "brightness": 0.5}: one light
                           switch, a group (device kind) or one device by id; on and brightness each optional
    POST /api/fans         {"fans": ["rear-lcd"], "color": "#FF0000", "brightness": 0.5}  hold those fans
                           {"fans": ["rear-lcd"], "release": true}  or {"release": true} for all of them
    POST /api/refresh      {}  re-read the run's registry source (`--registry`); answers with the state plus a "refresh"
                           report of what came back, what went, and what changed identity
    POST /api/screens      {"mode": "photo"|"identify"|"stats"|"off", "serials": ["69F1BC42741E1666"]}  (serials optional:
                           all screens that have the mode, but a live write names exactly one); answers with the state, whose "screens" says what each one last did
                           and which picture and placement each shows in Photo. With "image" (a library id) and/or
                           "placement" ({"x", "y", "zoom", "rotate"}, docs/screens.md), picks what one screen shows
                           in Photo, saved by a real run (and refreshes it if already in Photo); needs exactly one serial,
                           and loopback only (mode changes are separate requests)
    GET  /api/screens/library            the picture library: [{"id", "name", "width", "height"}], newest first (loopback only)
    POST /api/screens/library            {"remove": "<id>"}  take a picture out of the library (loopback only)
    POST /api/screens/upload?name=<file> the raw bytes of a JPEG, PNG, WebP, GIF, MP4 or MOV: adds it to the library (loopback only)
    GET  /api/screens/picture/<id>       a library picture (?thumb=1 for its small copy); ids only, never a path (loopback only)
    GET  /api/screens/preview?serial=..  the JPEG that screen would get in Photo (&image=<id>&x=&y=&zoom=&rotate=
                                         to try another picture or placement); drawn as the sent frame is, sends nothing (loopback only)
    GET  /api/ha/screens                 the screens and library by name, for Home Assistant: {"sending", "screens", "pictures"}
    POST /api/ha/screens/play            {"screen": "<name>", "picture": "<name>"}  show that library item on that screen
    POST /api/ha/screens/stop            {"screen": "<name>"}
    POST /api/ha/screens/upload?name=<file> raw bytes, as /api/screens/upload; answers {"added": "<name>"}.
                                         These four answer any client that sends the key from `illuminate screens
                                         home-assistant`, and nobody while there is no key; no picture bytes leave
                                         this PC through them (podle.screens.home_assistant, docs/screens.md)
    POST /api/palette      {"slug": "sakura", "colors": {"cyan": "#FF0000"}}  (preview; writes nothing)
    POST /api/save         {"slug": "sakura"}  (writes only that profile's [palette] colours)
    GET  /layout, /stream  device layout and live frames (as in the preview)

Local-only by default. `illuminate serve --host 0.0.0.0` exposes the site and API to the LAN
(for Home Assistant, see docs/home-assistant.md) with no authentication except the key on `/api/ha/screens`;
the PIN is still #10.
Requests are trusted only when their Host is a loopback name or - on a LAN bind - an IP literal,
which cannot be DNS-rebound, and any Origin they carry names that same host, so no other page on
the LAN can post here.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import socket
import threading
import time
from importlib import resources
from urllib.parse import parse_qs

from podle.config import list_profiles, load_profile, rgb_to_hex
from podle.control import Controller
from podle.outputs.preview import PreviewOutput, _Handler, _Server
from podle.screens import home_assistant
from podle.screens.library import MAX_CLIP_UPLOAD, check_upload_type, spool
from podle.screens.placement import Placement
from podle.themes import load_theme

MAX_BODY = 4096
# A refused or oversized request is answered, then its unread bytes are discarded - never parsed - before the
# socket closes: closing with unread data makes Windows send RST, which destroys the reply before the client reads
# it. Both limits bound what one such request can cost: at most this many bytes, for at most this long in total.
DISCARD_BYTES = 1 << 20
DISCARD_SECONDS = 2.0
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/site.css": ("site.css", "text/css; charset=utf-8")}
LOOPBACK = frozenset({"127.0.0.1", "localhost"})
# Python binds an empty host to every interface, exactly as "0.0.0.0" does, so both need a loopback URL.
WILDCARD = frozenset({"", "0.0.0.0"})
FORBIDDEN = (
    b"forbidden: this site answers only to a loopback name or to this PC's IP address,"
    b" and only to pages from that same address.\n"
    b"From another machine, open it by the PC's IP address - a hostname URL is always refused.\n"
)


def profile_summaries(active: str | None) -> list[dict]:
    out = []
    for slug in list_profiles():
        try:
            p = load_profile(slug)
            theme = load_theme(p.theme)
            palette = dict(getattr(theme, "PALETTE", {}))
            palette.update({k: rgb_to_hex(v) for k, v in p.palette.items()})
            out.append({
                "slug": slug, "name": p.name, "theme": p.theme, "react": p.react, "lcd": bool(p.lcd),
                "palette": palette, "active": slug == active,
            })
        except Exception as e:  # a broken profile shouldn't break the list
            out.append({"slug": slug, "name": slug, "error": str(e), "palette": {}, "active": slug == active})
    return out


def selectable_profiles(active: str | None) -> list[str]:
    """Slugs a consumer may offer: those `load_profile` accepts, plus the active one, already installed."""
    slugs = [p["slug"] for p in profile_summaries(None) if "error" not in p]
    if active is not None and active not in slugs:
        slugs.append(active)
    return slugs


def _split(target: str) -> tuple[str, dict]:
    path, _, qs = target.partition("?")
    return path, parse_qs(qs, keep_blank_values=True)


def _one(query: dict, key: str) -> str | None:
    values = query.get(key)
    return values[-1] if values else None


def _flag(query: dict, key: str) -> bool:
    return (_one(query, key) or "") not in ("", "0", "false")


def _hostname(value: str) -> tuple[str, str]:
    """Split a Host header value into (name, port): 'a:1' -> ('a', '1')."""
    name, _, port = value.partition(":")
    return name, port


def _lan_bind(host: str) -> bool:
    return host not in LOOPBACK


class SiteServer:
    def __init__(
        self,
        controller: Controller,
        preview: PreviewOutput,
        host: str = "127.0.0.1",
        port: int = 8877,
        ha_key: str | None = None,
    ):
        self.controller, self.preview = controller, preview
        self.host, self.port = host, port
        self.ha_key = ha_key  # the Authorization value Home Assistant sends; None: no access for it
        self._server: _SiteHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        """A URL that actually connects: a wildcard bind is reachable here as loopback."""
        port = self._server.server_address[1] if self._server else self.port
        host = "127.0.0.1" if self.host in WILDCARD else self.host
        return f"http://{host}:{port}/"

    def bind(self) -> None:
        self._server = _SiteHTTPServer((self.host, self.port), _SiteHandler)
        self._server.preview = self.preview
        self._server.controller = self.controller
        self._server.lan = _lan_bind(self.host)
        self._server.ha_key = self.ha_key

    def start(self) -> None:
        thread = threading.Thread(target=self._server.serve_forever, name="podle-site", daemon=True)
        thread.start()
        self._thread = thread

    def open(self) -> None:
        self.bind()
        self.start()

    def close(self) -> None:
        server, self._server = self._server, None
        thread, self._thread = self._thread, None
        if server is not None:
            if thread is not None:
                server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2.0)


class _SiteHTTPServer(_Server):
    controller: Controller
    lan: bool
    ha_key: str | None

    def allows(self, hostport: str) -> bool:
        """A Host/Origin value we serve: our port, and a name that can't be DNS-rebound."""
        name, port = _hostname(hostport)
        if port != str(self.server_address[1]):
            return False
        if name.lower() in LOOPBACK:
            return True
        if not self.lan:
            return False
        try:
            ipaddress.ip_address(name)  # an IP literal is first-party: rebinding needs a DNS name
        except ValueError:
            return False
        return True


class RefusingHandler:
    """Answer a request whose body is not read, then drop what the client still sends (see `_refuse`)."""

    def _refuse(self, code: int, ctype: str, body: bytes) -> None:
        """Answer a request whose body we will not read, so the answer still reaches the client.

        Every request refused before its body is read goes through here (and so must any future upload handler):
        reply, end our side, then discard what the client still sends, bounded by DISCARD_BYTES and DISCARD_SECONDS.
        """
        self._reply(code, ctype, body)
        self.close_connection = True
        self._discard()

    def _discard(self) -> int:
        """Read and drop request bytes until the client closes or a limit is hit; returns how many were dropped."""
        dropped = 0
        deadline = time.monotonic() + DISCARD_SECONDS
        try:
            self.connection.shutdown(socket.SHUT_WR)  # the reply is complete: the client sees EOF and closes
            while dropped < DISCARD_BYTES:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.connection.settimeout(left)
                chunk = self.rfile.read1(min(65536, DISCARD_BYTES - dropped))
                if not chunk:
                    break
                dropped += len(chunk)
        except OSError:  # includes the timeout: give up, the limits are reached
            pass
        return dropped


class _SiteHandler(RefusingHandler, _Handler):
    server: _SiteHTTPServer

    def do_GET(self):
        if not self._trusted():
            return
        path, query = _split(self.path)
        ctl = self.server.controller
        if path in STATIC:
            name, ctype = STATIC[path]
            self._reply(200, ctype, resources.files("podle.web").joinpath(name).read_bytes())
        elif path == "/api/profiles":
            self._json(200, profile_summaries(ctl.profile.slug if ctl.profile else None))
        elif path == "/api/state":
            state = self._state()
            self._json(200, {**state, "profiles": selectable_profiles(state["profile"])})
        elif path.startswith("/api/screens/"):
            if self._local_only():
                self._screens_get(path, query)
        elif path == "/api/ha/screens":
            if self._ha_allowed():
                self._ha_get()
        elif path == "/layout":
            self._reply(200, "application/json", self.server.preview._layout)
        elif path == "/stream":
            self._stream()
        else:
            self._reply(404, "text/plain", b"not found")

    def _screens_get(self, path: str, query: dict) -> None:
        """The picture library, one of its pictures, or a screen's preview. Library ids only: never a path."""
        ctl = self.server.controller
        try:
            screens = ctl.screens_with_library()
            if path == "/api/screens/library":
                return self._json(200, screens.library.pictures())
            if path.startswith("/api/screens/picture/"):
                pid = path.removeprefix("/api/screens/picture/")
                data = screens.library.path(pid, thumb=_flag(query, "thumb")).read_bytes()
                return self._reply(200, "image/jpeg", data)
            if path == "/api/screens/preview":
                serial = _one(query, "serial")
                if not serial:
                    raise ValueError("name the screen: ?serial=<serial>")
                fields = {k: _one(query, k) for k in ("x", "y", "zoom", "rotate") if _one(query, k) is not None}
                placement = None
                if fields:
                    placement = Placement.parse({k: (int if k == "rotate" else float)(v) for k, v in fields.items()})
                return self._reply(200, "image/jpeg", screens.preview(serial, _one(query, "image"), placement))
        except FileNotFoundError as e:
            return self._json(404, {"error": str(e)})
        except (KeyError, ValueError, TypeError) as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:  # e.g. a stored picture that no longer decodes
            return self._json(500, {"error": f"{type(e).__name__}: {e}"})
        self._reply(404, "text/plain", b"not found")

    def _ha_allowed(self) -> bool:
        """Home Assistant's own endpoints: only with its key, wherever the request comes from."""
        key = self.server.ha_key
        if key is not None and hmac.compare_digest(self.headers.get("Authorization", "").encode(), key.encode()):
            return True
        if key is None:
            code, message = 403, "Home Assistant has no access to the screens: run `illuminate screens home-assistant`"
        else:
            code, message = 401, "wrong or missing key: copy the one from `illuminate screens home-assistant` again"
        self._refuse_unread(code, message)
        return False

    def _ha_get(self) -> None:
        """An empty list, not an error, while the screens are off: Home Assistant polls this."""
        ctl = self.server.controller
        try:
            screens = None if ctl.screens is None else ctl.screens_with_library()
            self._json(200, home_assistant.view(screens))
        except Exception as e:
            self._fail(500, e)

    def _fail(self, code: int, e: Exception) -> None:
        if self.path.startswith("/api/ha/"):
            message = home_assistant.public_error(e)
        else:
            message = f"{type(e).__name__}: {e}" if code == 500 else str(e)
        self._json(code, {"error": message})

    def _upload(self, query: dict, ha: bool = False) -> None:
        """POST /api/screens/upload (and Home Assistant's): one picture's raw bytes, checked and stored under a content id.

        A body of an acceptable length is always read in full before any other refusal, so the
        error reply is not lost to a connection reset (Windows resets a socket closed with unread data).
        """
        raw = self.headers.get("Content-Length")
        if raw is None or not raw.isdigit():
            return self._refuse_unread(400, "the upload needs a Content-Length")
        n = int(raw)
        if n > MAX_CLIP_UPLOAD:
            return self._refuse_unread(413, f"the upload is larger than {MAX_CLIP_UPLOAD >> 20} MB")
        ctl = self.server.controller
        try:
            body = spool(self.rfile, n)
            try:
                screens = ctl.screens_with_library()
                check_upload_type(self.headers.get("Content-Type"))
                picture = screens.library.add_file(body, n, _one(query, "name"))
            finally:
                body.close()
        except (KeyError, ValueError, TypeError) as e:
            return self._fail(400, e)
        except Exception as e:
            return self._fail(500, e)
        if ha:
            return self._json(200, {"added": home_assistant.name_of(picture)})
        self._json(200, {"picture": picture, "pictures": screens.library.pictures()})

    def _is_local(self) -> bool:
        try:
            addr = ipaddress.ip_address(self.client_address[0].split("%", 1)[0])
            return (getattr(addr, "ipv4_mapped", None) or addr).is_loopback
        except ValueError:
            return False

    def _state(self) -> dict:
        state = self.server.controller.state()
        local = self._is_local()
        if not local:
            state["react"] = {k: state["react"][k] for k in ("mode", "modes", "delay")}
        if state.get("screens") is not None and not local:
            # Pictures stay on this PC: never advertise the editor to a LAN client, or it would poll 403s.
            state = {**state, "screens": {**state["screens"], "library": False}}
        return state

    def _local_only(self, unread: bool = False) -> bool:
        """Personal pictures stay on this PC: refuse a picture request from any non-loopback client, whatever the bind."""
        local = self._is_local()
        if not local:
            message = "forbidden: pictures stay on this PC, so they can only be used from the PC running illuminate serve"
            if unread:
                self._refuse_unread(403, message)
            else:
                self._json(403, {"error": message})
        return local

    def _refuse_unread(self, code: int, message: str) -> None:
        """Answer an upload whose body we will not read, and close the connection after it."""
        self._refuse(code, "application/json", json.dumps({"error": message}).encode())

    def do_POST(self):
        if not self._trusted():
            return
        path, query = _split(self.path)
        if path == "/api/screens/upload":
            if not self._local_only(unread=True):
                return
            return self._upload(query)
        if path.startswith("/api/ha/"):
            if not self._ha_allowed():
                return
            if path == "/api/ha/screens/upload":
                return self._upload(query, ha=True)
        ctl = self.server.controller
        refresh = None
        try:
            body = self._body()
            if path == "/api/profile":
                ctl.switch(str(body["slug"]))
            elif path == "/api/react":
                ctl.set_react(body.get("mode"))
            elif path == "/api/power":
                if not isinstance(body.get("on"), bool):
                    raise ValueError("on must be true or false")
                ctl.set_power(body["on"])
            elif path == "/api/masters":
                kw = {k: body[k] for k in ("brightness", "speed", "groups") if k in body}
                if "groups" in kw and not isinstance(kw["groups"], dict):
                    raise ValueError("groups must be an object")
                ctl.set_masters(**kw)
            elif path == "/api/lights":
                ctl.set_light(body.get("group"), body.get("device"), body.get("on"), body.get("brightness"))
            elif path == "/api/refresh":
                refresh = ctl.refresh_devices()
            elif path == "/api/fans":
                fans = body.get("fans")
                if fans is not None and not isinstance(fans, list):
                    raise ValueError("fans must be a list of fan ids")
                if body.get("release"):
                    ctl.release_fans(fans)
                elif fans:
                    ctl.hold_fans(fans, body.get("color"), body.get("brightness"))
                else:
                    raise ValueError("name the fans to hold, or pass release")
            elif path == "/api/screens":
                if ("image" in body or "placement" in body) and not self._local_only():
                    return
                serials = body.get("serials")
                if serials is not None and not (isinstance(serials, list) and all(isinstance(x, str) for x in serials)):
                    raise ValueError("serials must be a list of screen serials")
                if "image" in body or "placement" in body:
                    image = body.get("image")
                    if image is not None and not isinstance(image, str):
                        raise ValueError("image must be a library picture id")
                    placement = Placement.parse(body.get("placement")) if "placement" in body else None
                    ctl.pick_screen(serials, image, placement)
                else:
                    ctl.set_screens(str(body.get("mode", "")), serials)
            elif path == "/api/screens/library":
                if not self._local_only():
                    return
                if not isinstance(body.get("remove"), str):
                    raise ValueError("name the picture to remove: {\"remove\": \"<id>\"}")
                ctl.screens_with_library().library.remove(body["remove"])
                return self._json(200, ctl.screens.library.pictures())
            elif path == "/api/ha/screens/play":
                home_assistant.play(ctl.screens_with_library(), body.get("screen"), body.get("picture"))
                return self._ha_get()
            elif path == "/api/ha/screens/stop":
                home_assistant.stop(ctl.screens_with_library(), body.get("screen"))
                return self._ha_get()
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
        except Unread as e:
            return self._refuse(400, "application/json", json.dumps({"error": str(e)}).encode())
        except (KeyError, ValueError, TypeError, FileNotFoundError) as e:
            return self._fail(400, e)
        except Exception as e:  # e.g. a signal failed to start
            return self._fail(500, e)
        state = self._state()
        self._json(200, state if refresh is None else {**state, "refresh": refresh})

    def _trusted(self) -> bool:
        """Only hosts we answer as, and only pages from that same host (blocks DNS rebinding and cross-site POSTs)."""
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if not self.server.allows(host) or (origin is not None and origin.removeprefix("http://") != host):
            self._refuse(403, "text/plain", FORBIDDEN)
            return False
        return True

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise Unread("bad Content-Length") from None
        if n < 0:
            raise Unread("bad Content-Length")
        if n > MAX_BODY:
            raise Unread("request too large")
        data = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _json(self, code: int, obj) -> None:
        self._reply(code, "application/json", json.dumps(obj).encode())


class Unread(ValueError):
    """A request body we refuse without reading (too large, or no usable length)."""
