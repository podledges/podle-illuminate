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
<meta name="theme-color" content="#1a1d1c">
<title>Screen media</title>
<style>
/* Glass Terminal: one mono size on a 20px row, square corners, a pale bar for the human's choice. */
:root { color-scheme: dark; --row:20px; --tint:rgba(23,23,23,.88); --solid:#171717; --ink:#d8dcdd; --strong:#f2f4f4;
        --muted:#7e8a8a; --bar:#dde5e9; --on-bar:#1f2428; --meta:#c9b6f2; --lime:#9bbf5a; --rule:#8c93a8; --focus:#9a8fc7;
        --wash:rgba(221,229,233,.08); --pressed:rgba(221,229,233,.16); --error:#c9675f; --teal:#2c4644; }
*, *::before, *::after { box-sizing:border-box; }
html { background:var(--teal); scrollbar-color:var(--lime) transparent; scrollbar-width:thin; -webkit-text-size-adjust:100%; }
body { margin:0; color:var(--ink); letter-spacing:.02em; font-feature-settings:"liga" 0,"calt" 0; -webkit-tap-highlight-color:transparent;
       font:400 14px/var(--row) "Geist Mono","Commit Mono","Cascadia Code","Cascadia Mono","JetBrains Mono",Consolas,ui-monospace,monospace; }
/* The wallpaper the pane floats over: a 120x120 pixel tile, scaled by 12 and kept sharp. Fixed, so it never scrolls. */
body::before { content:""; position:fixed; inset:0; z-index:-1; image-rendering:pixelated; background:var(--teal)
  url(data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAHgAAAB4AgMAAABECt5BAAAADFBMVEUsRkQ/YlyO2MNrLiprtBp8AAAEGklEQVR42pWXz4ojNxDGfxItcHxqiAU5+hIY5hnCjgK7sLf0QiuwYQ/zJvFDJJBbJpDDZtpLvOQFmkAeISHHIce0Az6ZgR62c9Cflrptk+gwaLqkqtJXX32SATCA+rbmG/yQG0DYypm0RRhgRTqErRQmzP3HNcIswwolvbev/YfygeHX4+jCWAMVy/sfwUCplDXRqIoWAP3iwxtox7g1DdAXgLgpeHoMlr4Bhs4tlaDr8ukw3AFw/V2WPAV0DSiAe758oAdE3e8oD273FdD/3Br4g8c/fWzDIeZnawABcBfNilOjiJt8auNQRpin5P8M5DJC7aCAciUjvpvJsh5l9sK72aeAvXt7vAXxvByS2FWcPeMWDX2zdRlpZw5F5cqFUEaOe3ajo7+UfQ4givfQt+kB7LDl6DBZD/JjIC2xw69vttQ8lEUKQOP/DMDyCH0r42my3XBMIR62ogbPAVV1bXpaXzJYzyokDKCN2xWrYGvQQDFWkH48eRNnC5LWESbzisgj1ck+z6QcEt9VOl9UzVNWhjNDh9jyq6nzAlFHcsh+uvOJmiGaYVEtkiTCZGiDmcdQCMfCLdqOqZbJdNobBRxYHkHUdO1hmogEdolYuEy1SSofHI39o02ofXGqoXTtwZbAyvDyfBmECXWYjhUyAACw2UyOdeWzO1ucmLx26CiPmGtzqexNQlpRhRINzS6TnqgDbE5HMReEaLq0TTrrhxMSkZdmA3XoxcXJJXXuImXvxlxMN6WP+1wCWmLS8sMi+D6cQ/mVAfRLzwF54kzVyLUPqAWXxqdnLRIUsZHUi5ygQmrgIeXxEmKPDSM6okqQKoPziOSQSG44tLiQsM3sc9mZ3kQ5kSZMUfyv4QE3jivaYJyYprGVLeFDxl1RhcTz4K7qlTNn1TwReD8qL1PnTgwqOePd8v773VlYAG4j7XbRudzc/VcwknPXZ47n2QLWmli4ij2tsHaiU+JUq42ZD2eYUSRs8Dq5PalPNdokgriZmecqjAwFHvtoGJk4rX9OqCr1ZOl+G/vJvWRkXBDB8kJh3cGKqvvdNO5SVoibNlcmnexWWGtdq61sRM2MDdr6i15/flFMvQLL6/tN3rMuO/8w4fotGFBVOb1lznRvgFdMwFrPaZMw9bMHD32RNND1T2635mbMK2HLG9dS5vVHoKxFGcb8imd//wM9NAg7vKdzL+zxPbJKfgtMlYeCvaoOZdeiTZM/ak3rM6/eGdj3n6ToeWW7A+0Zs8oUwVXsFrqT7O6yBrY18EuCc3i3BEKoPY8DgHpVB6CF+yFg6drJI0P1QMEwV9Kn+ETJhVN8scsrm2nLOr9VhyZ3HK5CW4dbYX5/q2pIteBudf65cUU9t1VclD2fvViBRKwv6twIs13NGx5GGZskuYZ/AU14A92k5CDqAAAAAElFTkSuQmCC) 0 0/1440px 1440px; }
::selection { background:var(--bar); color:var(--on-bar); }
/* Text stops 20px short of the right edge; the pale bars run on to the 12px scroll gutter. */
main { display:flex; flex-direction:column; min-height:100vh; min-height:100dvh; max-width:560px; margin:0 auto; background:var(--tint);
       padding:max(var(--row),env(safe-area-inset-top)) max(20px,env(safe-area-inset-right)) 0 max(8px,env(safe-area-inset-left)); }
h1 { font:inherit; font-weight:700; color:var(--strong); margin:0 0 var(--row); }
p { margin:0; }
button, label { font:inherit; letter-spacing:inherit; touch-action:manipulation; }
.sr { position:absolute; width:1px; height:1px; margin:-1px; padding:0; border:0; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
.screens { border:0; min-width:0; margin:0 -8px var(--row); padding:0; }
.screens label { display:flex; gap:16px; align-items:flex-start; min-height:40px; padding:10px 8px; cursor:pointer; position:relative; }
.screens .name { flex:1; min-width:0; overflow-wrap:anywhere; }
.screens .state { white-space:nowrap; color:var(--meta); }
.screens label:has(:checked) .state { color:inherit; }
.screens label:has(:checked) { background:var(--bar); color:var(--on-bar); }
/* The lime mark in the scroll gutter, level with the screen that is picked. */
.screens label:has(:checked)::after { content:""; position:absolute; top:0; bottom:0; right:-12px; width:4px; background:var(--lime); }
.stage { flex:1 0 176px; container-type:size; display:grid; place-items:center; }
.face { width:min(280px,100%); width:min(360px,100cqw,100cqh); aspect-ratio:1; border-radius:50%; border:1px solid var(--rule);
        overflow:hidden; position:relative; background:#000; touch-action:none; user-select:none; -webkit-user-select:none; }
.face[data-shape="square"] { border-radius:0; }
.face.ready { cursor:grab; }
.face.ready:active { cursor:grabbing; }
.face img { width:100%; height:100%; display:block; pointer-events:none; }
.face img[hidden] { display:none; }
.face .empty { position:absolute; inset:0; display:grid; place-items:center; padding:0 var(--row); color:var(--muted); text-align:center; }
.face:has(img:not([hidden])) .empty { display:none; }
.unready { visibility:hidden; }
.zoom { display:flex; align-items:center; gap:16px; height:40px; margin-top:var(--row); }
.zoom:has(:disabled) { color:var(--muted); }
.zoom output { min-width:4ch; text-align:right; }
input[type=range] { -webkit-appearance:none; appearance:none; flex:1; min-width:0; height:40px; margin:0; background:none; cursor:pointer; }
input[type=range] { --track:var(--rule); }
input[type=range]:disabled { --track:rgba(140,147,168,.35); }
input[type=range]::-webkit-slider-runnable-track { height:var(--row); background:linear-gradient(var(--track),var(--track)) center/100% 1px no-repeat; }
input[type=range]::-moz-range-track { height:1px; background:var(--track); }
input[type=range]::-webkit-slider-thumb { -webkit-appearance:none; width:16px; height:var(--row); border:0; border-radius:0; background:var(--ink); }
input[type=range]::-moz-range-thumb { width:16px; height:var(--row); border:0; border-radius:0; background:var(--ink); }
input[type=range]:disabled { cursor:default; }
input[type=range]:disabled::-webkit-slider-thumb { background:var(--muted); }
input[type=range]:disabled::-moz-range-thumb { background:var(--muted); }
.tools { display:flex; flex-wrap:wrap; gap:0 8px; margin:0 -8px; }
.tool { display:inline-flex; align-items:center; white-space:pre; height:40px; padding:0 8px; border:0; border-radius:0; background:none; color:var(--ink); cursor:pointer; }
.tool:active { background:var(--pressed); color:var(--strong); }
.tool:disabled { color:var(--muted); cursor:default; background:none; }
.tool.add { margin-left:auto; }
footer { margin:var(--row) -8px 0; padding:var(--row) 8px max(8px,env(safe-area-inset-bottom)); border-top:1px solid var(--rule); }
/* The one primary action: three rows tall, not the style's one-row button, because a thumb presses it. */
.go { display:block; width:calc(100% + 16px); min-height:60px; margin:0 -8px; padding:var(--row) 8px; font-weight:700; border:0; border-radius:0; background:var(--bar); color:var(--on-bar);
      text-align:left; overflow-wrap:anywhere; cursor:pointer; }
.go:active { background:var(--strong); }
.go:disabled, .go:disabled:active { background:var(--wash); color:var(--muted); cursor:not-allowed; }
.said { min-height:calc(2 * var(--row)); margin:var(--row) -8px 0; padding:0 8px; overflow-wrap:anywhere; }
.said:has(span:not(:empty)) { background:var(--solid); }
#error { color:var(--error); }
.meta { color:var(--meta); text-align:right; margin-top:var(--row); }
:focus-visible, .screens label:has(:focus-visible), .tool:has(:focus-visible) { outline:2px solid var(--focus); outline-offset:2px; }
.tool:focus-visible, .tool:has(:focus-visible), input[type=range]:focus-visible, .screens label:has(:focus-visible) { outline-offset:-2px; }
.go:focus-visible, .screens label:has(:checked:focus-visible) { outline:2px solid var(--on-bar); outline-offset:-4px; }
@media (hover:hover) {
  .screens label:hover:not(:has(:checked)), .tool:hover:not(:disabled) { background:var(--wash); color:var(--strong); }
  .go:hover:not(:disabled) { background:var(--strong); }
}
/* A short phone gives its blank rows to the round view. */
@media (max-height:700px) { main { padding-top:max(8px,env(safe-area-inset-top)); } h1, .screens { margin-bottom:8px; } footer, .meta { margin-top:0; } }
/* On a wide screen the pane floats: wallpaper all round it, the green window outline on four sides. */
@media (min-width:600px) { main { min-height:calc(100vh - 40px); min-height:calc(100dvh - 40px); margin:20px auto; outline:1px solid #2e7d1e; } }
@media (prefers-reduced-transparency:reduce) { main { background:var(--solid); } }
@media (forced-colors:active) { .screens label:has(:checked) { outline:2px solid Highlight; outline-offset:-2px; } .go { border:1px solid ButtonText; } }
</style>
</head>
<body>
<main>
  <h1>Show a picture on a screen</h1>
  <fieldset class="screens" id="screens"><legend class="sr">Screen</legend></fieldset>
  <div class="stage">
    <div class="face" id="face" data-shape="circle" tabindex="0" role="group"
         aria-label="Round 400 by 400 picture position. Drag it, or use the arrow keys, to move it.">
      <img id="preview" alt="What the screen will show" width="400" height="400" draggable="false" hidden>
      <span class="empty" id="empty">The picture will appear here.</span>
    </div>
  </div>
  <div class="zoom">
    <label for="zoom">Zoom</label>
    <input id="zoom" name="zoom" type="range" min="-100" max="100" value="0" aria-valuetext="100%" disabled>
    <output id="zoom-out" for="zoom">100%</output>
  </div>
  <div class="tools">
    <button type="button" class="tool" id="rotate" disabled><span aria-hidden="true">[ </span>rotate<span aria-hidden="true"> ]</span></button>
    <button type="button" class="tool" id="reset" disabled><span aria-hidden="true">[ </span>reset<span aria-hidden="true"> ]</span></button>
    <label class="tool add unready" id="another"><span aria-hidden="true">[ </span>add a file<span aria-hidden="true"> ]</span><input class="sr" id="file" name="file" type="file" accept="__ACCEPT__"></label>
  </div>
  <footer>
    <button type="button" class="go" id="show">add a file</button>
    <p class="said"><span id="error" role="alert"></span> <span id="note" role="status"></span></p>
    <p class="meta" id="mode">&nbsp;</p>
  </footer>
</main>
<script>
class Lost extends Error {}
const reach = (path, opt) => fetch(path, opt).catch(() => { throw new Lost(); });
const api = (path, opt) => reach(path, opt).then(async r => {
  const t = await r.text();
  if (!r.ok) throw new Error((() => { try { return JSON.parse(t).error } catch { return t || r.status } })());
  const type = r.headers.get("content-type") || "";
  if (type.includes("json")) return JSON.parse(t);
  return t;
});
const fit = () => ({x:0,y:0,zoom:1,rotate:0});
const state = { screens: [], lost: false, unsaved: false, picking: false, showingHint: false, image: null, placement: fit(), dragging: null };
const $ = id => document.getElementById(id);
const serial = () => document.querySelector("#screens input:checked")?.value || "";
const currentScreen = () => state.screens.find(s => s.serial === serial()) || null;
const label = () => currentScreen()?.label || "the screen";
// One line under the pale button: what failed, in red, then the PC's own words on what to do.
// A request that never reached the PC is its own case: the browser's text for it ("Failed to fetch") helps nobody.
const hint = () => {
  const s = currentScreen();
  if (!s) return "Drag to move. The preview is what the screen will show.";
  return `Drag to move. The ${s.shape === "square" ? "square" : "round"} ${s.size}x${s.size} view is what the screen will show.`;
};
const say = (note, failed = "") => {
  $("error").textContent = failed;
  const useHint = !note && !failed && Boolean(state.image);
  state.showingHint = useHint;
  $("note").textContent = useHint ? hint() : note;
};
function lost() {
  state.lost = true;
  $("mode").textContent = "not connected";
  for (const now of document.querySelectorAll("#screens .state")) now.textContent = "unknown";
  say("Check that the PC is on and Tailscale is connected.", "No answer from the PC.");
}
const fail = failed => e => e instanceof Lost ? lost()
  : say(String(e.message).replace(/^./, c => c.toUpperCase()).replace(/[^.!?]$/, "$&."), failed);
// In a dry run the PC builds every frame and sends none, so a screen there only "would play".
const doing = s => !s.available ? "unavailable"
  : s.device_error ? "not answering"
  : s.error ? "picture problem"
  : s.mode === "photo" ? (s.sending ? "playing" : "would play")
  : s.mode === "off" ? (s.picture ? "stopped" : "no picture")
  : s.mode;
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
  f.setAttribute("aria-label", `${shape === "square" ? "Square" : "Round"} ${size} by ${size} picture position. Drag it, or use the arrow keys, to move it.`);
  if (state.lost) return;
  const prefix = shape === "square" ? `square ${size}x${size} - ` : "";
  if (!screen.available) {
    $("mode").textContent = screen.unavailable_reason || "unavailable";
  } else if (!screen.sending) {
    $("mode").textContent = prefix + "dry run - nothing is sent";
  } else {
    $("mode").textContent = prefix + "live";
  }
}
function targetScreen(screens) {
  const target = new URLSearchParams(location.search).get("target");
  const matched = target && screens.find(s => s.kind === target);
  return { screen: matched || screens[0] || null, missing: Boolean(target && !matched) };
}
// The screens as rows: the pale one is picked, and each says what it is doing.
function listScreens(wanted) {
  const picked = wanted || serial() || targetScreen(state.screens).screen?.serial;
  $("screens").replaceChildren($("screens").firstElementChild, ...state.screens.map(s => {
    const row = document.createElement("label");
    const pick = Object.assign(document.createElement("input"), { type: "radio", name: "serial", value: s.serial, className: "sr" });
    pick.checked = s.serial === picked;
    const name = Object.assign(document.createElement("span"), { className: "name", textContent: s.label });
    const now = Object.assign(document.createElement("span"), { className: "state", textContent: doing(s) });
    row.append(pick, name, now);
    return row;
  }));
}
// The one pale button is always the next step: add a picture first, then show it.
function ready() {
  const has = Boolean(state.image);
  const s = currentScreen();
  for (const id of ["zoom", "rotate", "reset"]) $(id).disabled = !has;
  $("another").classList.toggle("unready", !has);
  if (!$("error").textContent && (state.showingHint || !$("note").textContent)) say("");
  $("face").classList.toggle("ready", has);
  $("show").textContent = has ? "show on " + label() : "add a file";
  $("show").disabled = Boolean(has && s && !s.available);
}
// The slider runs -100..100 and is even in ratio: 25% at one end, 100% in the middle, 400% at the other.
function zoomed() {
  $("zoom").value = Math.round(Math.log(state.placement.zoom) / Math.log(4) * 100);
  percent();
}
function percent() {
  $("zoom-out").textContent = Math.round(state.placement.zoom * 100) + "%";
  $("zoom").setAttribute("aria-valuetext", $("zoom-out").textContent);
}
let previewUrl = null, previewBusy = false, previewDirty = false, previewSeq = 0;
const refresh = () => state.screens.length ? ask().then(ready) : load();
const recover = () => state.lost ? refresh().catch(() => {}) : Promise.resolve();
async function fetchPreview() {
  ready();
  const seq = ++previewSeq;
  if (!serial() || !state.image) {
    if (previewUrl) { URL.revokeObjectURL(previewUrl); previewUrl = null; }
    $("preview").hidden = true;
    $("empty").hidden = false;
    await recover();
    return;
  }
  const r = await reach("preview?" + qs());
  if (!r.ok) {
    if (seq !== previewSeq) return;
    const err = (await r.json()).error || "preview failed";
    await recover();
    throw new Error(err);
  }
  const blob = await r.blob();
  if (seq !== previewSeq) return;
  const url = URL.createObjectURL(blob);
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = url;
  $("preview").src = url;
  $("preview").hidden = false;
  $("empty").hidden = true;
  await recover();
}
async function refreshPreview() {
  if (previewBusy) { previewDirty = true; return; }
  previewBusy = true;
  try {
    do { previewDirty = false; await fetchPreview(); } while (previewDirty);
  } finally { previewBusy = false; }
}
// A move, zoom or turn makes the last message stale, so the line goes back to the hint (an error stays until answered).
const redraw = () => { if (!$("error").textContent) say(""); return refreshPreview().catch(fail("No preview.")); };
function adopt(screen) {
  if (state.unsaved) return;
  state.image = screen && screen.image || null;
  state.placement = screen && screen.image ? {...screen.placement} : fit();
  zoomed();
}
// What each screen is doing, asked again whenever the page comes back into view: the card may have changed it.
async function ask(wanted) {
  adoptState(await api("state"), wanted);
}
function adoptState(data, wanted) {
  if (state.lost) { state.lost = false; say(""); }  // the PC is back
  state.screens = data.screens;
  listScreens(wanted);
  applyScreenMeta(currentScreen());
}
async function load() {
  const data = await api("state");
  const { screen: initial, missing } = targetScreen(data.screens);
  adoptState(data, initial && initial.serial);
  adopt(initial);
  if (missing) say("Requested screen target is not configured on this PC.");
  await refreshPreview();
}
$("zoom").addEventListener("input", () => {
  state.placement.zoom = Math.round(4 ** (Number($("zoom").value) / 100) * 100) / 100;
  percent();
  redraw();
});
$("rotate").onclick = () => {
  state.placement.rotate = (state.placement.rotate + 90) % 360;
  redraw();
};
$("reset").onclick = () => {
  state.placement = fit();
  zoomed();
  redraw();
};
$("file").onclick = () => { state.picking = true; };
const closedPicker = () => {
  state.picking = false;
  if (!state.screens.length) load().catch(fail("The PC refused."));
};
$("file").oncancel = closedPicker;
$("file").onchange = async () => {
  const file = $("file").files[0];
  if (!file) { closedPicker(); return; }
  say("Adding " + file.name + " ...");
  try {
    const r = await reach("upload?name=" + encodeURIComponent(file.name), {
      method: "POST", body: file, headers: {"Content-Type": file.type || "application/octet-stream"},
    });
    const body = await r.json();
    if (!r.ok) { await recover(); throw new Error(body.error || "upload failed"); }
    if (state.lost) await ask();
    state.unsaved = true;
    state.image = body.picture.id;
    state.placement = fit();
    zoomed();
    const extra = body.picture.frames > 1 ? (" (" + body.picture.frames + " frames)") : "";
    say("Added " + body.picture.name + extra + ".");
    await refreshPreview();
  } catch (e) { fail("File not added.")(e); }
  finally { $("file").value = ""; closedPicker(); }
};
let showSeq = 0;
$("show").onclick = async () => {
  if (!state.image) return $("file").click();
  const seq = ++showSeq;
  say("");
  const targetSerial = serial();
  const targetLabel = label();
  const body = JSON.stringify({ serial: targetSerial, image: state.image, placement: state.placement });
  const target = data => data.screens.find(x => x.serial === targetSerial);
  try {
    const current = await api("state");
    if (state.lost) { adoptState(current); ready(); }
    const before = target(current).frames;
    const next = await api("show", { method: "POST", headers: {"Content-Type": "application/json"}, body });
    adoptState(next);
    ready();
    state.unsaved = false;
    if (!target(next).sending) {
      say("Dry run: would show on " + targetLabel + ".");
      return;
    }
    say("Sending to " + targetLabel + " ...");
    for (let poll = 0; poll < 10; poll++) {
      await new Promise(done => setTimeout(done, 500));
      const polled = await api("state");
      if (seq !== showSeq) return;
      const screen = target(polled);
      if (screen.error) {
        adoptState(polled);
        ready();
        say("", screen.error);
        return;
      }
      if (screen.frames > before) {
        adoptState(polled);
        ready();
        say("Showing on " + targetLabel + ".");
        return;
      }
    }
    say("No confirmation from " + targetLabel + " yet.");
  } catch (e) { if (seq === showSeq) fail("Not shown.")(e); }
};
$("screens").onchange = () => {
  previewSeq++;
  if (!state.lost) $("error").textContent = "";
  const s = currentScreen();
  applyScreenMeta(s);
  adopt(s);
  redraw();
};
const face = $("face");
const move = (x, y) => {
  state.placement.x = Math.max(-1, Math.min(1, x));
  state.placement.y = Math.max(-1, Math.min(1, y));
  redraw();
};
face.addEventListener("pointerdown", ev => {
  if (!state.image) return;
  face.setPointerCapture(ev.pointerId);
  state.dragging = { x: ev.clientX, y: ev.clientY, px: state.placement.x, py: state.placement.y, size: face.getBoundingClientRect().width };
});
face.addEventListener("pointermove", ev => {
  if (!state.dragging) return;
  const d = state.dragging;
  move(d.px + (ev.clientX - d.x) / d.size, d.py + (ev.clientY - d.y) / d.size);
});
const endDrag = () => { state.dragging = null; };
face.addEventListener("pointerup", endDrag);
face.addEventListener("pointercancel", endDrag);
// The same arrow keys as the control site's picture: a small step, or a big one with Shift.
const KEYS = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
face.addEventListener("keydown", ev => {
  if (!state.image || !KEYS[ev.key]) return;
  ev.preventDefault();
  const step = ev.shiftKey ? 0.1 : 0.02;
  move(state.placement.x + KEYS[ev.key][0] * step, state.placement.y + KEYS[ev.key][1] * step);
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden || state.picking) return;
  refresh().catch(fail("The PC refused."));
});
load().catch(fail("The PC refused."));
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
