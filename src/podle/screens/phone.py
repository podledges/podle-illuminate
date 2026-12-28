"""A phone bridge for the TL fan LCDs and the CPU cooler screen, one screen at a time.

The control site's picture library stays loopback-only (`docs/screens.md`). This command is a
separate bind on this PC's Tailscale IPv4 address, never on every interface: it never shares
`illuminate serve`'s socket, never drives lighting, and never answers without the per-launch secret
in the URL. `illuminate serve --screens --phone` runs the same page over the site's own screens.

The secret lives only in that process. Restarting prints a new URL. The pages under `/p/<secret>/`
are the only ones that can upload, preview, or pick; everything else 404s, except `/edit`.

`/edit` is a fixed address for a button (the Home Assistant card's Edit / crop). It holds no secret:
it asks Tailscale who is calling and sends only this PC owner's other devices on to the secret page.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from podle.screens.library import ACCEPT, MAX_CLIP_UPLOAD, check_upload_type, spool
from podle.screens.placement import Placement
from podle.serve import MAX_BODY, RefusingHandler, Unread

TOKEN_BYTES = 18
TAILNET = ipaddress.ip_network("100.64.0.0/10")
EDIT_TARGETS = frozenset({"h2s"})
PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Screen media</title>
<style>
:root { color-scheme: dark; --bg:#120e16; --ink:#fff1e6; --dim:#8a7e8c; --pink:#ff9ed8; --cyan:#5ce1e6; }
html,body { margin:0; background:var(--bg); color:var(--ink); font:16px/1.4 system-ui,sans-serif; }
main { max-width:28rem; margin:0 auto; padding:1rem 1rem 3rem; }
h1 { font-size:1.1rem; font-weight:600; margin:0 0 .75rem; }
label, p, button { font: inherit; }
.face { width:min(80vw,20rem); aspect-ratio:1; margin:0 auto 1rem; border-radius:50%; overflow:hidden;
        background:#0c0a12; border:3px solid var(--cyan); touch-action:none; position:relative; }
.face[data-shape="square"] { border-radius:0; }
.face img { width:100%; height:100%; object-fit:cover; display:block; }
.face .empty { position:absolute; inset:0; display:grid; place-items:center; color:var(--dim); text-align:center; padding:1rem; pointer-events:none; }
.face:has(img:not([hidden])) .empty { display:none; }
.row { display:flex; gap:.5rem; flex-wrap:wrap; margin:.5rem 0; align-items:center; }
select, input[type=file], button { background:#1c1620; color:var(--ink); border:1px solid #3a3040; border-radius:.5rem; padding:.5rem .7rem; }
button { background:var(--pink); color:#120e16; border:0; font-weight:600; }
button:disabled { opacity:.45; cursor:not-allowed; }
input[type=range] { width:100%; }
.note { color:var(--dim); font-size:.85rem; min-height:1.2em; }
.error { color:#ff8aa0; min-height:1.2em; }
</style>
</head>
<body>
<main>
  <h1>Show a picture on a screen</h1>
  <p class="note" id="hint">JPEG, PNG, WebP, GIF, MP4 or MOV. The preview matches what the screen will show.</p>
  <label class="row">Screen
    <select id="serial"></select>
    <span class="note" id="target-meta"></span>
  </label>
  <div class="face" id="face" data-shape="circle" aria-label="Round 400 by 400 screen preview">
    <img id="preview" alt="" hidden>
    <span class="empty" id="empty">Upload a picture</span>
  </div>
  <label class="row">Zoom <output id="zoom-out">100%</output></label>
  <input id="zoom" type="range" min="25" max="400" value="100">
  <div class="row">
    <button type="button" id="rotate">Rotate</button>
    <button type="button" id="reset">Reset</button>
    <button type="button" id="show">Show on screen</button>
  </div>
  <label class="row">Add a file
    <input id="file" type="file" accept="__ACCEPT__">
  </label>
  <p class="note" id="mode"></p>
  <p class="note" id="note"></p>
  <p class="error" id="error"></p>
</main>
<script>
const api = (path, opt) => fetch(path, opt).then(async r => {
  const t = await r.text();
  if (!r.ok) throw new Error((() => { try { return JSON.parse(t).error } catch { return t || r.status } })());
  const type = r.headers.get("content-type") || "";
  if (type.includes("json")) return JSON.parse(t);
  return t;
});
const state = { screens: [], unsaved: false, image: null, placement: {x:0,y:0,zoom:1,rotate:0}, dragging: null };
const $ = id => document.getElementById(id);
const serial = () => $("serial").value;
const currentScreen = () => state.screens.find(x => x.serial === serial()) || null;
function qs() {
  const p = state.placement;
  const q = new URLSearchParams({ serial: serial(), x: p.x, y: p.y, zoom: p.zoom, rotate: p.rotate });
  if (state.image) q.set("image", state.image);
  return q;
}
function applyScreenMeta(screen) {
  if (!screen) return;
  const { shape, size } = screen;
  const f = $("face");
  f.dataset.shape = shape;
  f.setAttribute("aria-label", shape === "square"
    ? `Square ${size} by ${size} screen preview`
    : `Round ${size} by ${size} screen preview`);
  $("hint").textContent = shape === "square"
    ? `JPEG, PNG, WebP, GIF, MP4 or MOV. The square ${size}x${size} view is what the screen will show.`
    : `JPEG, PNG, WebP, GIF, MP4 or MOV. The round ${size}x${size} view is what the screen will show.`;
  $("target-meta").textContent = shape === "square" ? `Square · ${size}x${size}` : `Round · ${size}x${size}`;
  $("show").disabled = !screen.available;
  if (!screen.available) {
    $("mode").textContent = screen.unavailable_reason;
  } else if (!screen.sending) {
    $("mode").textContent = "Dry run: nothing is sent to the screens.";
  } else {
    $("mode").textContent = "";
  }
}
let previewUrl = null, previewBusy = false, previewDirty = false, previewSeq = 0;
async function fetchPreview() {
  const seq = ++previewSeq;
  if (!serial() || !state.image) {
    if (previewUrl) { URL.revokeObjectURL(previewUrl); previewUrl = null; }
    $("preview").hidden = true;
    $("empty").hidden = false;
    return;
  }
  const r = await fetch("preview?" + qs());
  if (!r.ok) {
    if (seq !== previewSeq) return;
    throw new Error((await r.json()).error || "preview failed");
  }
  const blob = await r.blob();
  if (seq !== previewSeq) return;
  const url = URL.createObjectURL(blob);
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = url;
  $("preview").src = url;
  $("preview").hidden = false;
  $("empty").hidden = true;
}
async function refreshPreview() {
  if (previewBusy) { previewDirty = true; return; }
  previewBusy = true;
  try {
    do { previewDirty = false; await fetchPreview(); } while (previewDirty);
  } finally { previewBusy = false; }
}
function adopt(screen) {
  state.image = screen && screen.image || null;
  state.placement = screen && screen.image ? {...screen.placement} : {x:0,y:0,zoom:1,rotate:0};
  $("zoom").value = Math.round(state.placement.zoom * 100);
  $("zoom-out").textContent = $("zoom").value + "%";
}
async function load() {
  const data = await api("state");
  state.screens = data.screens;
  $("serial").innerHTML = data.screens.map(s =>
    `<option value="${s.serial}">${s.label}</option>`).join("");
  const target = new URLSearchParams(location.search).get("target");
  let initial = data.screens[0] || null;
  if (target) {
    const matched = data.screens.find(s => s.kind === target);
    if (matched) {
      initial = matched;
      $("serial").value = matched.serial;
    } else {
      $("note").textContent = "Requested screen target is not configured on this PC.";
    }
  }
  applyScreenMeta(initial);
  adopt(initial);
  await refreshPreview();
}
$("zoom").addEventListener("input", () => {
  $("zoom-out").textContent = $("zoom").value + "%";
  state.placement.zoom = Number($("zoom").value) / 100;
  refreshPreview().catch(e => $("error").textContent = e.message);
});
$("rotate").onclick = () => {
  state.placement.rotate = (state.placement.rotate + 90) % 360;
  refreshPreview().catch(e => $("error").textContent = e.message);
};
$("reset").onclick = () => {
  state.placement = {x:0,y:0,zoom:1,rotate:0};
  $("zoom").value = 100;
  $("zoom-out").textContent = "100%";
  refreshPreview().catch(e => $("error").textContent = e.message);
};
$("file").onchange = async () => {
  const file = $("file").files[0];
  $("file").value = "";
  if (!file) return;
  $("note").textContent = "Adding " + file.name + "…";
  $("error").textContent = "";
  try {
    const r = await fetch("upload?name=" + encodeURIComponent(file.name), {
      method: "POST", body: file, headers: {"Content-Type": file.type || "application/octet-stream"},
    });
    const body = await r.json();
    if (!r.ok) throw new Error(body.error || "upload failed");
    state.image = body.picture.id;
    state.unsaved = true;
    state.placement = {x:0,y:0,zoom:1,rotate:0};
    $("zoom").value = 100;
    $("zoom-out").textContent = "100%";
    const extra = body.picture.frames > 1 ? (" (" + body.picture.frames + " frames)") : "";
    $("note").textContent = "Added " + body.picture.name + extra + ".";
    await refreshPreview();
  } catch (e) { $("error").textContent = e.message; }
};
let showSeq = 0;
$("show").onclick = async () => {
  const seq = ++showSeq;
  $("error").textContent = "";
  const targetSerial = serial();
  const targetLabel = $("serial").selectedOptions[0]?.textContent || "the screen";
  const body = JSON.stringify({ serial: targetSerial, image: state.image, placement: state.placement });
  const target = data => data.screens.find(x => x.serial === targetSerial);
  try {
    const before = target(await api("state")).frames;
    const next = await api("show", { method: "POST", headers: {"Content-Type": "application/json"}, body });
    state.screens = next.screens;
    state.unsaved = false;
    applyScreenMeta(currentScreen());
    if (!target(next).sending) {
      $("note").textContent = "Dry run: would show on " + targetLabel + ".";
      return;
    }
    $("note").textContent = "Sending to " + targetLabel + "…";
    for (let poll = 0; poll < 10; poll++) {
      await new Promise(done => setTimeout(done, 500));
      const screen = target(await api("state"));
      if (seq !== showSeq) return;
      if (screen.error) {
        $("note").textContent = "";
        $("error").textContent = screen.error;
        return;
      }
      if (screen.frames > before) {
        $("note").textContent = "Showing on " + targetLabel + ".";
        return;
      }
    }
    $("note").textContent = "No confirmation from " + targetLabel + " yet.";
  } catch (e) { if (seq === showSeq) $("error").textContent = e.message; }
};
$("serial").onchange = async () => {
  previewSeq++;
  const s = currentScreen();
  applyScreenMeta(s);
  if (!state.unsaved) adopt(s);
  await refreshPreview().catch(e => $("error").textContent = e.message);
};
const face = $("face");
face.addEventListener("pointerdown", ev => {
  if (!state.image) return;
  face.setPointerCapture(ev.pointerId);
  state.dragging = { x: ev.clientX, y: ev.clientY, px: state.placement.x, py: state.placement.y };
});
face.addEventListener("pointermove", ev => {
  if (!state.dragging) return;
  const box = face.getBoundingClientRect();
  state.placement.x = Math.max(-1, Math.min(1, state.dragging.px + (ev.clientX - state.dragging.x) / box.width));
  state.placement.y = Math.max(-1, Math.min(1, state.dragging.py + (ev.clientY - state.dragging.y) / box.height));
  refreshPreview().catch(e => $("error").textContent = e.message);
});
const endDrag = () => { state.dragging = null; };
face.addEventListener("pointerup", endDrag);
face.addEventListener("pointercancel", endDrag);
load().catch(e => $("error").textContent = e.message);
</script>
</body>
</html>
"""


def new_secret() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def _tailnet_address(text: str) -> str | None:
    try:
        ip = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    return str(ip) if ip in TAILNET else None


def tailscale_ipv4() -> str | None:
    """The Tailscale IPv4 address `tailscale ip -4` reports, or None when Tailscale is missing, stopped or logged out."""
    exe = shutil.which("tailscale")
    if exe is None:
        return None
    try:
        done = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return _tailnet_address(done.stdout.splitlines()[0]) if done.returncode == 0 and done.stdout.strip() else None


def tailnet_owner(ip: str) -> int | None:
    """The Tailscale user who owns the device at `ip`, or None: unknown, a tagged (ownerless) device, or no answer."""
    exe = shutil.which("tailscale")
    if exe is None:
        return None
    try:
        done = subprocess.run([exe, "whois", "--json", ip], capture_output=True, encoding="utf-8", timeout=5, check=False)
        who = json.loads(done.stdout) if done.returncode == 0 else {}
        return None if who["Node"].get("Tags") else int(who["UserProfile"]["ID"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return None


class PhoneServer:
    """The phone page's HTTP server: one secret, one ScreenManager."""

    def __init__(self, manager, secret: str, host: str, port: int = 8878):
        self.manager = manager
        self.secret = secret
        self.host, self.port = host, port
        self._server: _PhoneHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        port = self._server.server_address[1] if self._server else self.port
        return f"http://{self.host}:{port}/p/{self.secret}/"

    @property
    def edit_url(self) -> str:
        """The fixed address without the secret, for this PC owner's own Tailscale devices."""
        port = self._server.server_address[1] if self._server else self.port
        return f"http://{self.host}:{port}/edit"

    def open(self) -> None:
        self._server = _PhoneHTTPServer((self.host, self.port), _PhoneHandler)
        self._server.phone = self
        self._thread = threading.Thread(target=self._server.serve_forever, name="podle-screens-phone", daemon=True)
        self._thread.start()

    def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)


class _PhoneHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows, reuse would let two phone pages share a port silently
    phone: PhoneServer


class _PhoneHandler(RefusingHandler, BaseHTTPRequestHandler):
    server: _PhoneHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if urlparse(self.path).path == "/edit":
            return self._edit()
        path, query = self._under_secret()
        if path is None:
            return
        mgr = self.server.phone.manager
        try:
            if path in ("", "/"):
                return self._reply(200, "text/html; charset=utf-8", PAGE.replace("__ACCEPT__", ACCEPT).encode())
            if path == "/state":
                return self._json(200, mgr.state())
            if path == "/preview":
                serial = _one(query, "serial")
                if not serial:
                    raise ValueError("name the screen: ?serial=<serial>")
                fields = {k: _one(query, k) for k in ("x", "y", "zoom", "rotate") if _one(query, k) is not None}
                placement = None
                if fields:
                    placement = Placement.parse({k: (int if k == "rotate" else float)(v) for k, v in fields.items()})
                jpeg = mgr.preview(serial, _one(query, "image"), placement)
                return self._reply(200, "image/jpeg", jpeg)
        except FileNotFoundError as e:
            return self._json(404, {"error": str(e)})
        except (KeyError, ValueError, TypeError) as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": f"{type(e).__name__}: {e}"})
        self._not_found()

    def do_POST(self):
        path, query = self._under_secret()
        if path is None:
            return
        mgr = self.server.phone.manager
        try:
            if path == "/upload":
                return self._upload(query)
            if path == "/show":
                body = self._body()
                serial = body.get("serial")
                image = body.get("image")
                if not isinstance(serial, str) or not serial:
                    raise ValueError("name the screen")
                if not isinstance(image, str) or not image:
                    raise ValueError("name the picture")
                placement = Placement.parse(body.get("placement")) if "placement" in body else None
                mgr.set_pick(serial, image, placement, show=True)
                return self._json(200, mgr.state())
        except Unread as e:
            return self._refuse(400, "application/json", json.dumps({"error": str(e)}).encode())
        except FileNotFoundError as e:
            return self._json(404, {"error": str(e)})
        except (KeyError, ValueError, TypeError) as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": f"{type(e).__name__}: {e}"})
        self._not_found()

    def _edit(self) -> None:
        """Send this PC owner's own Tailscale devices to the secret page; tell anyone else why not."""
        phone = self.server.phone
        peer = self.client_address[0]
        why = None
        if f"http://{self.headers.get('Host', '')}/edit" != phone.edit_url:  # another name could be DNS-rebound
            why = f"open this page by its own address: {phone.edit_url}"
        elif peer == phone.host:  # Home Assistant's server on this PC looks exactly like this PC
            why = "this opens on your other Tailscale devices; on this PC, use the control site"
        else:
            owner = tailnet_owner(phone.host)
            if owner is None or tailnet_owner(peer) != owner:
                why = "only the Tailscale devices of this PC's owner can open this page"
        if why is not None:
            return self._reply(403, "text/plain; charset=utf-8", why.encode())
        target = _one(parse_qs(urlparse(self.path).query), "target")
        suffix = f"?target={target}" if target in EDIT_TARGETS else ""
        self.send_response(302)
        self.send_header("Location", f"/p/{phone.secret}/{suffix}")
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _not_found(self) -> None:
        if self.command == "POST":
            return self._refuse(404, "text/plain", b"not found")
        self._reply(404, "text/plain", b"not found")

    def _under_secret(self):
        parsed = urlparse(self.path)
        prefix = f"/p/{self.server.phone.secret}"
        if parsed.path == prefix:  # the page's relative fetches need the trailing slash
            self.send_response(308)
            self.send_header("Location", prefix + "/" + (f"?{parsed.query}" if parsed.query else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None, None
        if not parsed.path.startswith(prefix + "/"):
            self._not_found()
            return None, None
        rest = parsed.path[len(prefix):] or "/"
        return rest, parse_qs(parsed.query, keep_blank_values=True)

    def _upload(self, query):
        raw = self.headers.get("Content-Length")
        if raw is None or not raw.isdigit():
            raise Unread("the upload needs a Content-Length")
        n = int(raw)
        if n > MAX_CLIP_UPLOAD:
            return self._refuse(
                413, "application/json",
                json.dumps({"error": f"the upload is larger than {MAX_CLIP_UPLOAD >> 20} MB"}).encode(),
            )
        body = spool(self.rfile, n)
        try:
            check_upload_type(self.headers.get("Content-Type"))
            picture = self.server.phone.manager.library.add_file(body, n, _one(query, "name"))
        finally:
            body.close()
        return self._json(200, {"picture": picture, "pictures": self.server.phone.manager.library.pictures()})

    def _body(self) -> dict:
        raw = self.headers.get("Content-Length") or "0"
        if not raw.isdigit():
            raise Unread("bad Content-Length")
        n = int(raw)
        if n > MAX_BODY:
            raise Unread("request too large")
        data = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _json(self, code: int, obj) -> None:
        self._reply(code, "application/json", json.dumps(obj).encode())

    def _reply(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")  # `/edit` needs no secret, so no other site may frame the page
        self.end_headers()
        self.wfile.write(body)


def _one(query: dict, key: str) -> str | None:
    values = query.get(key)
    return values[-1] if values else None
