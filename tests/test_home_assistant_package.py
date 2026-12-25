"""The Home Assistant package (`integrations/home-assistant/podle_illuminate.yaml`) against the API it calls.

Home Assistant itself is not installed here, so this checks what can break silently on our side: every
endpoint the package names is one `illuminate serve` answers, every field it reads is one `/api/state`
returns, and nothing in it names a profile or a device - adding either on the PC must need no edit there.
`docs/home-assistant.md` records the run against a real Home Assistant.
"""

import json
import re
from pathlib import Path

from podle.config import device_id, list_profiles
from podle.control import GROUPS

from test_serve import make_controller, request
from podle.serve import SiteServer

PACKAGE = Path(__file__).resolve().parent.parent / "integrations" / "home-assistant" / "podle_illuminate.yaml"


def text() -> str:
    return PACKAGE.read_text(encoding="utf-8")


def test_the_package_file_name_is_a_valid_home_assistant_package_slug():
    """`!include_dir_named packages` keys each package by file name, and Home Assistant refuses a
    name that is not a slug ("invalid slug podle-illuminate (try podle_illuminate)")."""
    assert re.fullmatch(r"[a-z0-9_]+", PACKAGE.stem)


def test_every_endpoint_the_package_calls_is_served(devices):
    paths = set(re.findall(r"http://192\.168\.1\.20:8877(/api/[a-z/]+)", text()))
    assert paths == {"/api/state", "/api/profile", "/api/power", "/api/masters", "/api/lights"}
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
    preview.open()
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        bodies = {
            "/api/profile": {"slug": "cyberpunk"},
            "/api/power": {"on": True},
            "/api/masters": {"brightness": 0.5},
            "/api/lights": {"group": "strimer", "on": True},
        }
        for path in paths - {"/api/state"}:
            status, _ = request(srv, "POST", path, bodies[path])
            assert status == 200, path
        status, body = request(srv, "GET", "/api/state")
        state = json.loads(body)
    finally:
        srv.close()
        preview.close()
        ctl.close()
    assert status == 200
    for attr in ("profile", "name", "on", "masters", "profiles", "lights", "fps"):
        assert attr in state, attr
    # The group lights read lights.groups.<group>.on / .brightness for these three names.
    for group in re.findall(r"^\s+group: (\w+)$", text(), re.M):
        assert group in GROUPS and set(state["lights"]["groups"][group]) >= {"on", "brightness"}


def test_the_light_script_names_groups_exactly_as_the_api_does():
    assert re.search(r"light in \['fans', 'strimer', 'pump'\]", text())
    assert list(GROUPS) == ["fans", "strimer", "pump"]


def test_the_package_names_no_profile_and_no_device(devices):
    """Profiles and devices come from the PC: the select's options and the light ids are read from
    /api/state, so a new profiles/*.toml or devices.toml entry shows up with no edit here."""
    body = "\n".join(line for line in text().splitlines() if not line.lstrip().startswith("#"))
    for slug in list_profiles():
        assert not re.search(rf"\b{re.escape(slug)}\b", body), slug
    for d in devices:
        assert device_id(d) not in body, d.name
