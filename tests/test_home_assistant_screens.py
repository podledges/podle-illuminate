"""The fan screens for Home Assistant: its keyed endpoints, the package and card that use them, and `/edit`.

As in `test_home_assistant_package.py`, the YAML is loaded into a model and its templates are rendered with Jinja
against what the real API answers. The trust boundary checked here is the one in `docs/screens.md`.
Dry-run transports only; nothing opens USB.
"""

import hashlib
import http.client
import io
import json
import posixpath
import re
import shlex
import socket
import tempfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote, urlparse

import pytest
import yaml
from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment

pytest.importorskip("PIL")

from podle.config import COOLER_SCREEN_LABEL, Screen, load_screens, media_screens  # noqa: E402
from podle.outputs.h2s_lcd import DryRunH2STransport  # noqa: E402
from podle.outputs.tl_lcd import ScreenManager  # noqa: E402
from podle.screens import home_assistant, phone  # noqa: E402
from podle.screens.library import ScreenLibrary  # noqa: E402
from podle.screens.placement import DEFAULT, Placement  # noqa: E402
from podle.serve import SiteServer  # noqa: E402

from test_screen_picker import REAR, Recorder, gif, idle, png  # noqa: E402
from test_serve import make_controller  # noqa: E402

FOLDER = Path(__file__).resolve().parent.parent / "integrations" / "home-assistant"
PACKAGE = FOLDER / "podle_illuminate_screens.yaml"
CARD = FOLDER / "podle_illuminate_screens_card.yaml"
KEY = "Bearer " + "k" * 43
HEADERS = {"Authorization": KEY}
ENDPOINTS = [
    ("GET", "/api/ha/screens"),
    ("POST", "/api/ha/screens/play"),
    ("POST", "/api/ha/screens/stop"),
    ("POST", "/api/ha/screens/upload?name=x.png"),
]


class _Loader(yaml.SafeLoader):
    """Reads `!include` as Home Assistant would, given the key file the PC writes."""


def _include(loader, node):
    assert node.value == home_assistant.KEY_FILE
    return yaml.safe_load(f"Authorization: {KEY}\n")


_Loader.add_constructor("!include", _include)


@pytest.fixture(scope="module")
def package() -> dict:
    return yaml.load(PACKAGE.read_text(encoding="utf-8"), _Loader)


def _named(name: str, data: bytes) -> str:
    return f"{name} ({hashlib.sha256(data).hexdigest()[:8]})"


def _serve(
    devices,
    tmp_path,
    key=KEY,
    host="127.0.0.1",
    screens=True,
    transport=None,
    listed=None,
    send=True,
    cooler_live=False,
    h2s_transport=None,
):
    ctl, preview = make_controller(devices)
    srv = SiteServer(ctl, preview, host=host, port=0, ha_key=key)
    srv.lib, srv.rec = ScreenLibrary(tmp_path / "lib"), transport or Recorder()
    if screens:
        ctl.screens = ScreenManager(
            listed or load_screens(),
            send=send,
            cooler_live=cooler_live,
            transport_factory=srv.rec,
            h2s_transport_factory=h2s_transport,
            library=srv.lib,
        )
        ctl.screens.start()
    srv.open()
    return srv


@pytest.fixture
def site(devices, tmp_path):
    srv = _serve(devices, tmp_path)
    yield srv
    srv.close()
    srv.controller.close()


def ask(srv, method, path, body=None, headers=HEADERS, ip="127.0.0.1"):
    port = srv._server.server_address[1]
    conn = http.client.HTTPConnection(ip, port, timeout=10)
    conn.request(method, path, json.dumps(body) if isinstance(body, dict) else body,
                 {"Host": f"{ip}:{port}", "Content-Type": "application/octet-stream", **headers})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, json.loads(data) if data[:1] in b"{[" else data


def test_play_stop_and_upload_by_name(site):
    status, body = ask(site, "POST", "/api/ha/screens/upload?name=frost%20sky.png", png())
    sky = _named("frost sky", png())
    assert (status, body) == (200, {"added": sky})
    status, view = ask(site, "GET", "/api/ha/screens")
    names = [s.label for s in load_screens()]
    assert status == 200 and list(view["screens"]) == names and view["pictures"] == [sky]

    status, view = ask(site, "POST", "/api/ha/screens/play", {"screen": "rear LCD", "picture": sky})
    idle(site.controller.screens)
    assert status == 200 and view["screens"]["rear LCD"] == {
        "mode": "photo",
        "picture": sky,
        "error": None,
        "shape": "circle",
        "size": 400,
        "available": True,
        "reason": None,
    }
    assert set(site.rec.made) == {REAR}  # one named screen, never the others

    ask(site, "POST", "/api/ha/screens/play", {"screen": names[0], "picture": sky})
    _, view = ask(site, "POST", "/api/ha/screens/stop", {"screen": "rear LCD"})
    assert [view["screens"][n]["mode"] for n in (names[0], "rear LCD")] == ["photo", "off"]
    for body in ({}, {"screen": None}):
        status, answer = ask(site, "POST", "/api/ha/screens/stop", body)
        assert status == 400 and "name the screen" in answer["error"]
    assert ask(site, "GET", "/api/ha/screens")[1]["screens"][names[0]]["mode"] == "photo"


def test_playing_the_same_picture_keeps_its_crop_and_another_starts_at_the_default_fit(site):
    mgr = site.controller.screens
    first, second = site.lib.add(png(), "one.png"), site.lib.add(png(color=(1, 2, 3)), "two.png")
    crop = Placement(zoom=2, rotate=90)
    mgr.set_pick(REAR, first["id"], crop)
    ask(site, "POST", "/api/ha/screens/play", {"screen": "rear LCD", "picture": _named("one", png())})
    assert site.lib.picks()[REAR] == (first["id"], crop)
    ask(site, "POST", "/api/ha/screens/play", {"screen": "rear LCD", "picture": _named("two", png(color=(1, 2, 3)))})
    assert site.lib.picks()[REAR] == (second["id"], DEFAULT)


def test_a_full_name_keeps_meaning_that_picture_when_another_of_its_name_goes(site):
    data = [png(color=(n, 0, 0)) for n in (9, 99)]
    old, new = (_named("IMG_1", d) for d in data)
    assert [ask(site, "POST", "/api/ha/screens/upload?name=IMG_1.png", d)[1]["added"] for d in data] == [old, new]
    assert ask(site, "GET", "/api/ha/screens")[1]["pictures"] == [new, old]
    status, answer = ask(site, "POST", "/api/ha/screens/play", {"screen": "rear LCD", "picture": "IMG_1"})
    assert status == 400 and "no picture named" in answer["error"]

    older, newer = (hashlib.sha256(d).hexdigest()[:16] for d in data)
    site.lib.remove(older)
    status, view = ask(site, "POST", "/api/ha/screens/play", {"screen": "rear LCD", "picture": new})
    assert status == 200 and view["screens"]["rear LCD"]["picture"] == new
    assert site.lib.picks()[REAR][0] == newer
    for name in ("IMG_1", old):
        assert ask(site, "POST", "/api/ha/screens/play", {"screen": "rear LCD", "picture": name})[0] == 400


@pytest.mark.parametrize(("path", "body", "message"), [
    ("play", {"picture": "a"}, "name the screen"),
    ("play", {"screen": "rear LCD"}, "name the picture"),
    ("play", {"screen": REAR, "picture": "a"}, "no screen named"),
    ("play", {"screen": "rear LCD", "picture": "../a"}, "no picture named"),
    ("play", {"screen": ["rear LCD"], "picture": "a"}, "name the screen"),
    ("stop", {"screen": "nope"}, "no screen named"),
    ("upload?name=a.png", b"not a picture", "not a picture"),
])
def test_a_bad_request_is_refused_with_the_reason(site, path, body, message):
    status, answer = ask(site, "POST", f"/api/ha/screens/{path}", body)
    assert status == 400 and message in answer["error"]
    assert not site.rec.made and site.lib.pictures() == []


def test_an_upload_over_the_pixel_limit_is_refused_with_its_size_and_the_limit(site):
    from PIL import Image

    out = io.BytesIO()
    Image.new("1", (8001, 8001)).save(out, "PNG")
    status, answer = ask(site, "POST", "/api/ha/screens/upload?name=big.png", out.getvalue())
    assert status == 400 and "8001x8001" in answer["error"] and "64000000" in answer["error"]


def test_a_damaged_clip_is_refused_without_the_decoders_own_text(site):
    pytest.importorskip("av")
    data = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"junk" * 64
    status, answer = ask(site, "POST", "/api/ha/screens/upload?name=broken.mp4", data)
    assert status == 400 and "could not be read" in answer["error"]
    assert not any(private in answer["error"] for private in ("Errno", tempfile.gettempdir(), "/", "\\"))


def test_an_unreadable_upload_leaves_its_cause_on_the_pc(site, capsys):
    status, answer = ask(site, "POST", "/api/ha/screens/upload?name=cut.png", png()[:-40])
    assert status == 400 and "could not be read" in answer["error"] and "truncated" not in answer["error"]
    assert "OSError" in (err := capsys.readouterr().err) and "truncated" in err


# --- the trust boundary --------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": KEY + "x"}, {"Authorization": KEY[7:]}])
@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_every_endpoint_needs_the_key_even_from_this_pc(site, method, path, headers):
    status, answer = ask(site, method, path, png() if "upload" in path else {}, headers)
    assert status == 401 and "key" in answer["error"]
    assert site.lib.pictures() == []


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_without_a_key_file_nobody_has_access(devices, tmp_path, method, path):
    srv = _serve(devices, tmp_path, key=None)
    try:
        for headers in ({}, {"Authorization": ""}, {"Authorization": "None"}, HEADERS):
            assert ask(srv, method, path, {}, headers)[0] == 403
    finally:
        srv.close()
        srv.controller.close()


def test_from_the_lan_the_key_opens_these_endpoints_and_nothing_else(devices, tmp_path):
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # no packet is sent: this only picks the outgoing interface
        lan = probe.getsockname()[0]
    except OSError:
        pytest.skip("this machine has no non-loopback IPv4 address")
    finally:
        probe.close()
    srv = _serve(devices, tmp_path, host="0.0.0.0")
    try:
        pid = srv.lib.add(png(), "a.png")["id"]
        assert ask(srv, "GET", "/api/ha/screens", ip=lan)[0] == 200
        assert ask(srv, "GET", "/api/ha/screens", headers={}, ip=lan)[0] == 401
        for method, path, body in (
            ("GET", "/api/screens/library", None),
            ("GET", f"/api/screens/picture/{pid}", None),
            ("GET", f"/api/screens/preview?serial={REAR}&image={pid}", None),
            ("POST", "/api/screens/upload?name=x.png", png()),
            ("POST", "/api/screens/library", {"remove": pid}),
            ("POST", "/api/screens", {"serials": [REAR], "image": pid}),
        ):
            assert ask(srv, method, path, body, ip=lan)[0] == 403, path
    finally:
        srv.close()
        srv.controller.close()


def test_the_answers_hold_no_serial_id_or_path(site):
    pid = site.lib.add(png(), "a.png")["id"]
    play = {"screen": "rear LCD", "picture": _named("a", png())}
    assert ask(site, "POST", "/api/ha/screens/play", play)[0] == 200
    text = json.dumps(ask(site, "GET", "/api/ha/screens")[1])
    assert pid not in text and str(site.lib.root) not in text
    assert not any(s.serial in text for s in load_screens())


class Unplugged:
    def __init__(self, serial):
        self.serial = serial

    def open(self):
        raise RuntimeError(f"screen {self.serial} is not attached")

    def close(self):
        pass


def test_a_failure_tells_home_assistant_nothing_private(devices, tmp_path, capsys):
    srv = _serve(devices, tmp_path, transport=Unplugged)
    try:
        pid = srv.lib.add(png(), "a.png")["id"]
        play = {"screen": "rear LCD", "picture": _named("a", png())}
        ask(srv, "POST", "/api/ha/screens/play", play)
        idle(srv.controller.screens)
        view = ask(srv, "GET", "/api/ha/screens")[1]
        assert view["screens"]["rear LCD"]["error"] and REAR not in json.dumps(view) and pid not in json.dumps(view)

        (srv.lib.root / "picks.json").write_text("{")
        status, answer = ask(srv, "POST", "/api/ha/screens/play", play)
        assert status == 400 and answer["error"] and str(srv.lib.root) not in answer["error"]
        assert "picks.json" in answer["error"]
        assert str(srv.lib.root) not in capsys.readouterr().err
    finally:
        srv.close()
        srv.controller.close()


def test_without_screens_the_list_is_empty_not_an_error(devices, tmp_path):
    srv = _serve(devices, tmp_path, screens=False)
    try:
        assert ask(srv, "GET", "/api/ha/screens") == (200, {"sending": False, "screens": {}, "pictures": []})
        status, answer = ask(srv, "POST", "/api/ha/screens/play", {"screen": "a", "picture": "b"})
        assert status == 400 and "--screens" in answer["error"]
    finally:
        srv.close()
        srv.controller.close()


def test_the_key_command_keeps_a_key_replaces_on_request_and_never_prints_it(tmp_path, monkeypatch, capsys):
    from podle.cli import main

    monkeypatch.setenv("PODLE_HOME", str(tmp_path))
    path = home_assistant.key_path()
    assert home_assistant.load_key(path) is None
    assert main(["screens", "home-assistant"]) == 0
    key = home_assistant.load_key(path)
    assert path.parent == tmp_path / "state" and yaml.safe_load(path.read_text()) == {"Authorization": key}
    assert main(["screens", "home-assistant"]) == 0 and home_assistant.load_key(path) == key
    assert main(["screens", "home-assistant", "--new"]) == 0
    new = home_assistant.load_key(path)
    assert new != key
    out = capsys.readouterr().out
    assert str(path) in out and key.split()[1] not in out and new.split()[1] not in out
    path.write_text("Authorization: Bearer short\n")
    with pytest.raises(ValueError, match="--new"):
        home_assistant.load_key(path)


# --- the package and the card --------------------------------------------------------------------

def render(template: str, **variables):
    """Home Assistant's rendering: a template's result is read back as a Python value where it is one."""
    env = NativeEnvironment(undefined=StrictUndefined)
    env.filters["to_json"] = lambda v: json.dumps(v)
    env.filters["urlencode"] = lambda v: quote(v, safe="")
    return env.from_string(template).render(**variables)


def text(template: str, **variables) -> str:
    from jinja2 import Environment

    env = Environment(undefined=StrictUndefined, trim_blocks=False)
    env.filters["to_json"] = lambda v: json.dumps(v)
    env.filters["urlencode"] = lambda v: quote(v, safe="")
    return env.from_string(template).render(**variables)


def test_every_command_in_the_package_works_against_the_api(site, package):
    pid = site.lib.add(gif(), "42.gif")["id"]
    assert pid
    rest = package["rest_command"]
    assert {c["headers"]["Authorization"] for c in rest.values()} == {KEY}
    calls = {
        "podle_illuminate_screens": {},
        "podle_illuminate_screen_play": {"screen": "rear LCD", "picture": _named("42", gif())},
        "podle_illuminate_screen_stop": {"screen": "rear LCD"},
    }
    assert set(calls) == set(rest)
    for name, data in calls.items():
        command = rest[name]
        body = text(command["payload"], **data) if "payload" in command else None
        status, answer = ask(site, command.get("method", "get").upper(), urlparse(command["url"]).path, body, command["headers"])
        assert status == 200 and set(answer) == {"sending", "screens", "pictures"}, name


@pytest.mark.parametrize("name", ["frost sky.png", "it's $(rm x) \"q\" `x` [1-3].png", "sub/été 100%&x=1.png", "a\\b.png"])
def test_an_upload_keeps_any_file_name_one_argument_and_the_key_off_the_command_line(site, package, name):
    command = package["shell_command"]["podle_illuminate_screen_upload"]
    program, args = command.split(" ", 1)  # as Home Assistant's shell_command runs a templated command: no shell
    argv = shlex.split(text(args, file=name))
    assert program == "curl" and argv[argv.index("--upload-file") + 1] == f"/media/{name}"
    assert argv[argv.index("--header") + 1] == f"@/config/packages/{home_assistant.KEY_FILE}"
    url = urlparse(argv[-1])
    status, answer = ask(site, "POST", f"{url.path}?{url.query}", png())
    assert status == 200 and answer["added"] in ask(site, "GET", "/api/ha/screens")[1]["pictures"]


@pytest.mark.parametrize("name", ["../config/secrets.yaml", "sub/../../config/secrets.yaml", ".."])
def test_the_upload_command_itself_reads_nothing_outside_the_media_folder(package, name):
    command = package["shell_command"]["podle_illuminate_screen_upload"]
    argv = shlex.split(text(command.split(" ", 1)[1], file=name))
    path = posixpath.normpath(argv[argv.index("--upload-file") + 1])
    assert path.startswith("/dev/null/")  # nothing can exist under a device file


def poll(package, shown, reply=None, at=0.0):
    """The package's own `variables` step, seeing the attributes `shown` and the rest_command's `reply`."""
    seen = {"state_attr": lambda e, a: shown.get(a), "now": lambda: type("Now", (), {"timestamp": lambda self: at})()}
    if reply is not None:
        seen["reply"] = {"status": reply[0], "content": reply[1]}
    for key, template in package["template"][0]["actions"][-1]["variables"].items():
        seen[key] = render(template, **seen)
    return seen["pc"]


def test_the_entities_show_what_the_api_answers_and_keep_a_pick_that_still_exists(site, package):
    site.lib.add(png(), "one.png")
    site.lib.add(png(color=(1, 2, 3)), "two.png")
    one, two = _named("one", png()), _named("two", png(color=(1, 2, 3)))
    pc = poll(package, {}, ask(site, "POST", "/api/ha/screens/play", {"screen": "rear LCD", "picture": one}))
    block = package["template"][0]
    sensor, (screen, picture) = block["sensor"][0], block["select"]
    assert render(sensor["state"], pc=pc) == 1
    attributes = {k: render(v, pc=pc) for k, v in sensor["attributes"].items()}
    assert attributes == {"screens": pc["screens"], "sending": True, "error": None, "since": None}
    this = type("This", (), {"state": "unknown"})
    assert render(screen["options"], pc=pc) == list(pc["screens"])
    assert render(screen["state"], pc=pc, this=this) == list(pc["screens"])[0]
    assert render(picture["options"], pc=pc) == pc["pictures"] == [two, one]
    assert render(picture["state"], pc=pc, this=this) == two
    this.state = one
    assert render(picture["state"], pc=pc, this=this) == one
    assert render(sensor["availability"], pc=pc) is True and render(sensor["availability"], pc={}) is False


def test_a_missed_poll_keeps_the_lists_and_a_longer_silence_drops_them(package):
    good = {"screens": {"attic": {"mode": "off", "picture": None, "error": None}}, "sending": True, "pictures": ["a", "b"]}
    shown = {"screens": good["screens"], "sending": True, "options": good["pictures"]}
    for reply in (None, (500, {"error": "x"})):
        kept = poll(package, shown, reply, at=100.0)
        assert kept == {**good, "since": 100.0}
    assert poll(package, {**shown, "since": 100.0}, at=110.0) == {**good, "since": 100.0}
    assert poll(package, {**shown, "since": 100.0}, at=130.0) == {}
    assert poll(package, {}, at=100.0) == {}


@pytest.mark.parametrize("key", [None, KEY])
def test_a_refused_key_reaches_the_card_in_the_pcs_words(devices, tmp_path, package, key):
    srv = _serve(devices, tmp_path, key=key)
    try:
        reply = ask(srv, "GET", "/api/ha/screens", headers={"Authorization": "Bearer old"})
    finally:
        srv.close()
        srv.controller.close()
    attic = {"mode": "off", "error": None, "shape": "circle", "size": 400, "available": True, "reason": None}
    pc = poll(package, {"screens": {"attic": attic}}, reply)
    block = package["template"][0]
    sensor = block["sensor"][0]
    assert render(sensor["availability"], pc=pc) is True and render(block["select"][0]["availability"], pc=pc) is False
    attributes = {k: render(v, pc=pc) for k, v in sensor["attributes"].items()}
    content = yaml.safe_load(CARD.read_text(encoding="utf-8"))["cards"][-1]["content"]
    shown = text(content, state_attr=lambda e, a: attributes[a])
    said = reply[1]["error"].replace("`", '"')  # its words, as a sentence, its command in plain quotes
    assert said[0].upper() + said[1:] in shown and "not running" not in shown


def test_the_lists_and_card_show_whatever_screens_the_pc_has(devices, tmp_path, package):
    listed = [Screen("AAAA000011112222", "attic", index=1), Screen("BBBB000011112222", "porch", index=2)]
    srv = _serve(devices, tmp_path, listed=listed)
    try:
        pc = poll(package, {}, ask(srv, "GET", "/api/ha/screens"))
    finally:
        srv.close()
        srv.controller.close()
    block = package["template"][0]
    select = block["select"][0]
    assert render(select["options"], pc=pc) == ["attic", "porch"]
    assert render(select["state"], pc=pc, this=type("This", (), {"state": "unknown"})) == "attic"
    attributes = {k: render(v, pc=pc) for k, v in block["sensor"][0]["attributes"].items()}
    content = yaml.safe_load(CARD.read_text(encoding="utf-8"))["cards"][-1]["content"]
    shown = text(content, state_attr=lambda e, a: attributes[a])
    assert [line for line in shown.splitlines() if line.startswith("- ")] == ["- **attic**: stopped", "- **porch**: stopped"]


@pytest.mark.parametrize(("sending", "heading", "warned"), [(True, "**Showing now**", False), (False, "**Would show**", True)])
def test_the_card_never_says_a_dry_run_is_showing(sending, heading, warned):
    content = yaml.safe_load(CARD.read_text(encoding="utf-8"))["cards"][-1]["content"]
    attic = {"mode": "photo", "picture": "frost (1a2b3c4d)", "error": None, "shape": "circle", "size": 400, "available": True, "reason": None}
    seen = {"screens": {"attic": attic}, "sending": sending, "error": None}
    shown = text(content, state_attr=lambda e, a: seen[a])
    assert heading in shown and ("Dry run" in shown) is warned
    assert "- **attic**: frost (1a2b3c4d)" in shown


def test_the_cards_controls_show_only_while_the_pc_lists_its_screens():
    title, controls, library, status = yaml.safe_load(CARD.read_text(encoding="utf-8"))["cards"]
    assert title["type"] == "heading" and status["type"] == "markdown"  # both stay when the PC is off, to say why
    assert status.get("text_only") is True

    def while_available(entity):
        return [{"condition": "state", "entity": entity, "state_not": "unavailable"}]

    assert controls["type"] == "conditional" and controls["conditions"] == while_available("select.podleilluminate_screen")
    # Upload needs the PC's screens. Edit / crop links to the phone page (round default or square cooler target).
    upload, edit_stack = library["cards"]
    assert (upload["card"]["name"], upload["conditions"]) == ("Upload", while_available("select.podleilluminate_screen"))
    edit_default, edit_cooler = edit_stack["cards"]
    assert edit_default["card"]["name"] == "Edit / crop" and edit_default["conditions"] == [
        {"condition": "state", "entity": "select.podleilluminate_screen", "state_not": COOLER_SCREEN_LABEL}
    ]
    assert edit_cooler["card"]["name"] == "Edit / crop" and edit_cooler["conditions"] == [
        {"condition": "state", "entity": "select.podleilluminate_screen", "state": COOLER_SCREEN_LABEL}
    ]
    shown = text(status["content"], state_attr=lambda e, a: None)
    assert "not running" in shown and "- **" not in shown


def test_the_scripts_default_to_the_picked_screen_and_picture(package):
    states = {"select.podleilluminate_screen": "side 1", "select.podleilluminate_picture": "42"}.get
    play = package["script"]["podleilluminate_screen_play"]["sequence"][0]["data"]
    stop = package["script"]["podleilluminate_screen_stop"]["sequence"][0]["data"]
    assert render(play, states=states) == {"screen": "side 1", "picture": "42"}  # a number-like name stays text
    assert render(play, states=states, screen="rear LCD", picture="7") == {"screen": "rear LCD", "picture": "7"}
    assert render(stop, states=states) == {"screen": "side 1"}


@pytest.mark.parametrize(("media", "refused"), [
    ("media-source://media_source/local/a.png", False),
    ("media-source://media_source/local/sub/a..b.png", False),
    ("media-source://media_source/local/../secrets.yaml", True),
    ("media-source://media_source/local/sub/../../secrets.yaml", True),
    ("media-source://tts/a", True),
    ("/config/secrets.yaml", True),
])
def test_an_upload_only_reads_the_media_folder(package, media, refused):
    steps = package["script"]["podleilluminate_screen_upload"]["sequence"]
    assert render(steps[1]["if"], media={"media_content_id": media}, root=steps[0]["variables"]["root"]) is refused
    assert steps[1]["then"][-1]["error"] is True  # and the script ends there


def test_the_card_uses_stock_cards_and_only_what_the_package_creates(site, package):
    card = yaml.safe_load(CARD.read_text(encoding="utf-8"))
    used, types, urls = set(), set(), []

    def walk(node):
        if isinstance(node, dict):
            if "type" in node:
                types.add(node["type"])
            used.update(node[k] for k in ("entity", "perform_action") if k in node)
            urls.extend(node[k] for k in ("url_path",) if k in node)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(card)
    assert not any(t.startswith("custom:") for t in types)
    made = {f"script.{s}" for s in package["script"]}
    for block in package["template"]:
        for domain in ("select", "sensor"):
            made |= {f"{domain}.{e['name'].lower().replace(' ', '_')}" for e in block[domain]}
    assert used <= made and {f"script.{s}" for s in package["script"]} <= used
    assert [urlparse(u).path for u in urls] == ["/edit", "/edit"]  # no secret in either conditional link
    assert sorted(urlparse(u).query for u in urls) == ["", "target=h2s"]

    content = card["cards"][-1]["content"]
    pc = ask(site, "GET", "/api/ha/screens")[1]
    shown = text(content, state_attr=lambda e, a: pc.get(a))
    assert [line for line in shown.splitlines() if line.startswith("- ")] == [f"- **{n}**: stopped" for n in pc["screens"]]
    assert "not running" in text(content, state_attr=lambda e, a: None)


# --- the Edit / crop address ---------------------------------------------------------------------

OWNER, OTHER = 11, 22


@pytest.fixture
def page(tmp_path):
    mgr = ScreenManager(media_screens(), send=False, library=ScreenLibrary(tmp_path / "lib"))
    srv = phone.PhoneServer(mgr, "secret-token", "127.0.0.1", port=0)
    srv.open()
    yield srv
    srv.close()
    mgr.close()


def edit(page, peer, monkeypatch, owners, host=None, path="/edit"):
    monkeypatch.setattr(phone, "tailnet_owner", owners.get)
    handler = page._server.RequestHandlerClass
    monkeypatch.setattr(handler, "setup", lambda self, _s=handler.setup: (setattr(self, "client_address", (peer, 1)), _s(self))[1])
    port = page._server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}"})
    r = conn.getresponse()
    body = r.read()
    conn.close()
    return r.status, r.getheader("Location"), body


def test_edit_sends_the_owners_other_devices_to_the_page(page, monkeypatch):
    owners = {"127.0.0.1": OWNER, "100.1.1.2": OWNER}
    assert edit(page, "100.1.1.2", monkeypatch, owners)[:2] == (302, "/p/secret-token/")
    assert edit(page, "100.1.1.2", monkeypatch, owners, path="/edit?target=h2s")[:2] == (302, "/p/secret-token/?target=h2s")
    # Unlisted query params are stripped, never echoed
    assert edit(page, "100.1.1.2", monkeypatch, owners, path="/edit?target=evil")[:2] == (302, "/p/secret-token/")


@pytest.mark.parametrize(("peer", "owners", "host"), [
    ("100.1.1.2", {"127.0.0.1": OWNER, "100.1.1.2": OTHER}, None),  # someone else on the tailnet
    ("100.1.1.2", {"127.0.0.1": OWNER}, None),  # unknown or tagged
    ("100.1.1.2", {}, None),  # Tailscale does not answer: never "None is None"
    ("127.0.0.1", {"127.0.0.1": OWNER}, None),  # this PC, which is also how Home Assistant's server looks
    ("100.1.1.2", {"127.0.0.1": OWNER, "100.1.1.2": OWNER}, "evil.example"),  # a rebound name
])
def test_edit_refuses_everyone_else_without_the_secret(page, monkeypatch, peer, owners, host):
    status, location, body = edit(page, peer, monkeypatch, owners, host)
    assert status == 403 and location is None and b"secret-token" not in body


@pytest.mark.parametrize(("code", "stdout", "owner"), [
    (0, '{"Node": {}, "UserProfile": {"ID": 11}}', 11),
    (0, '{"Node": {"Tags": ["tag:server"]}, "UserProfile": {"ID": 11}}', None),
    (0, '{"Node": {}}', None),
    (0, "[]", None),
    (0, "garbage", None),
    (1, "peer not found", None),
])
def test_the_tailnet_owner_is_only_what_the_cli_reports(monkeypatch, code, stdout, owner):
    done = type("Done", (), {"returncode": code, "stdout": stdout})
    monkeypatch.setattr(phone.shutil, "which", lambda name: "/usr/bin/tailscale")
    monkeypatch.setattr(phone.subprocess, "run", lambda *a, **k: done)
    assert phone.tailnet_owner("100.1.1.2") == owner


def test_no_other_site_may_frame_the_page(page):
    conn = http.client.HTTPConnection("127.0.0.1", page._server.server_address[1], timeout=10)
    conn.request("GET", "/p/secret-token/")
    r = conn.getresponse()
    r.read()
    assert r.status == 200 and r.getheader("X-Frame-Options") == "DENY"
    conn.close()


# --- serve ---------------------------------------------------------------------------------------

def test_serve_runs_the_phone_page_over_its_own_screens(monkeypatch, capsys):
    from podle.cli import main

    pages = []

    class Page(phone.PhoneServer):
        def __init__(self, manager, *a, **k):
            super().__init__(manager, *a, **k, port=0)
            pages.append(self)

    monkeypatch.setattr(phone, "PhoneServer", Page)
    monkeypatch.setattr(phone, "tailscale_ipv4", lambda: "127.0.0.1")
    base = ["serve", "sakura", "--preview-only", "--duration", "0.01", "--port", "0"]
    assert main([*base, "--screens", "--phone"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"edit page -> http://127\.0\.0\.1:\d+/edit", out) and "/p/" not in out
    assert len(pages) == 1 and pages[0]._server is None  # closed with the site

    monkeypatch.setattr(phone, "tailscale_ipv4", lambda: None)
    assert main([*base, "--screens", "--phone"]) == 0  # the lights never wait for Tailscale
    assert "edit page -> off" in capsys.readouterr().err
    assert main([*base, "--phone"]) == 2


# --- CPU cooler (HydroShift II LCD-S) in Home Assistant ------------------------------------------

def _pinned(serial):
    *fans, cooler = media_screens()
    return [*fans, replace(cooler, usb_serial=serial)]


def test_cooler_appears_as_fourth_square_target_redacts_ids_and_gates_live_writes(devices, tmp_path, package):
    listed = _pinned("A034SECRET99")
    assert len(listed) == 4 and listed[3].label == COOLER_SCREEN_LABEL

    # 1. Live server with --no-lcd: fans work, cooler is listed as square 480 unavailable
    srv = _serve(devices, tmp_path, listed=listed, send=True, cooler_live=False)
    try:
        sky = _named("sky", png())
        assert ask(srv, "POST", "/api/ha/screens/upload?name=sky.png", png())[0] == 200
        status, view = ask(srv, "GET", "/api/ha/screens")
        assert status == 200 and list(view["screens"])[-1] == COOLER_SCREEN_LABEL
        cooler = view["screens"][COOLER_SCREEN_LABEL]
        assert cooler["shape"] == "square" and cooler["size"] == 480
        assert cooler["available"] is False
        assert cooler["reason"] and "--no-lcd" in cooler["reason"]
        # Redaction: never leak logical H2S key, MAC, or USB pin
        raw = json.dumps(view)
        assert "H2S-" not in raw and "120EE4E566E1" not in raw and "A034SECRET99" not in raw

        # Play on unavailable cooler is refused with safe reason; Stop is still 200 idempotent
        st_play, ans_play = ask(srv, "POST", "/api/ha/screens/play", {"screen": COOLER_SCREEN_LABEL, "picture": sky})
        assert st_play == 400 and "--no-lcd" in ans_play["error"]
        assert ask(srv, "POST", "/api/ha/screens/stop", {"screen": COOLER_SCREEN_LABEL})[0] == 200

        # Card markdown clearly surfaces square 480x480 and unavailable reason
        content = yaml.safe_load(CARD.read_text(encoding="utf-8"))["cards"][-1]["content"]
        shown = text(content, state_attr=lambda e, a: view.get(a))
        assert "CPU cooler" in shown and "square" in shown and "480" in shown and "--no-lcd" in shown
    finally:
        srv.close()
        srv.controller.close()

    # 2. Dry-run server: upload, play, crop retention, and stop work on CPU cooler by name
    h2s_rec: dict[str, DryRunH2STransport] = {}
    srv_dry = _serve(
        devices,
        tmp_path / "dry",
        listed=listed,
        send=False,
        h2s_transport=lambda ser: h2s_rec.setdefault(ser, DryRunH2STransport(ser)),
    )
    try:
        sky = _named("sky", png())
        assert ask(srv_dry, "POST", "/api/ha/screens/upload?name=sky.png", png())[0] == 200
        status, view = ask(srv_dry, "POST", "/api/ha/screens/play", {"screen": COOLER_SCREEN_LABEL, "picture": sky})
        idle(srv_dry.controller.screens)
        assert status == 200 and view["screens"][COOLER_SCREEN_LABEL]["mode"] == "photo"
        assert view["screens"][COOLER_SCREEN_LABEL]["picture"] == sky
        assert h2s_rec["A034SECRET99"].count == 1
        assert ask(srv_dry, "POST", "/api/ha/screens/stop", {"screen": COOLER_SCREEN_LABEL})[0] == 200
        assert ask(srv_dry, "GET", "/api/ha/screens")[1]["screens"][COOLER_SCREEN_LABEL]["mode"] == "off"
    finally:
        srv_dry.close()
        srv_dry.controller.close()


def test_lan_screens_mode_treats_the_cooler_like_the_fans(devices, tmp_path):
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        lan = probe.getsockname()[0]
    except OSError:
        pytest.skip("this machine has no non-loopback IPv4 address")
    finally:
        probe.close()
    listed = _pinned("A034LAN01")
    h2s_serial = listed[3].serial
    srv = _serve(devices, tmp_path, host="0.0.0.0", listed=listed, send=False, h2s_transport=DryRunH2STransport)
    try:
        pid = srv.lib.add(png(), "a.png")["id"]
        srv.controller.screens.set_pick(h2s_serial, pid)
        srv.controller.screens.set_pick(REAR, pid)
        for serial in (h2s_serial, REAR):
            for mode in ("photo", "off"):
                st, _ = ask(srv, "POST", "/api/screens", {"mode": mode, "serials": [serial]}, headers={}, ip=lan)
                assert st == 200
    finally:
        srv.close()
        srv.controller.close()
