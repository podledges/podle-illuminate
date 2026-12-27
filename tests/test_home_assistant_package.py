"""The Home Assistant package (`integrations/home-assistant/podle_illuminate.yaml`) against the API it calls.

Home Assistant itself is not installed here, so the package is loaded into a model and its templates are
rendered with Jinja against the real `/api/state`: every endpoint it posts to is one `illuminate serve`
answers, every light reads the group the API names, the script scopes a group or a device as the API
expects, and nothing in it names a profile or a device - adding either on the PC must need no edit there.
The oracle is the API contract in `docs/home-assistant.md`. `docs/home-assistant.md` also records the run
against a real Home Assistant.
"""

import json
import re
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml
from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment

from podle.config import device_id, list_profiles
from podle.serve import SiteServer

from test_serve import make_controller, request

PACKAGE = Path(__file__).resolve().parent.parent / "integrations" / "home-assistant" / "podle_illuminate.yaml"
SENSOR = "sensor.podleilluminate_state"


@pytest.fixture(scope="module")
def package() -> dict:
    return yaml.safe_load(PACKAGE.read_text(encoding="utf-8"))


@contextmanager
def serving(devices):
    ctl, preview = make_controller(devices)
    ctl.switch("sakura-frost")
    preview.open()
    srv = SiteServer(ctl, preview, port=0)
    srv.open()
    try:
        yield srv
    finally:
        srv.close()
        preview.close()
        ctl.close()


def api_state(srv) -> dict:
    status, body = request(srv, "GET", "/api/state")
    assert status == 200
    return json.loads(body)


def render(template, state: dict, **variables):
    """What Home Assistant's template engine gives for `template`, with the PC's state in the sensor."""

    def state_attr(entity, attr):
        assert entity == SENSOR
        return state.get(attr)

    env = NativeEnvironment(undefined=StrictUndefined)
    return env.from_string(template).render(state_attr=state_attr, has_value=lambda entity: entity == SENSOR, **variables)


def template_lights(package) -> dict[str, dict]:
    return {light["name"]: light for block in package["template"] if "light" in block for light in block["light"]}


def test_the_package_file_name_is_a_valid_home_assistant_package_slug():
    """`!include_dir_named packages` keys each package by file name, and Home Assistant refuses a
    name that is not a slug ("invalid slug podle-illuminate (try podle_illuminate)")."""
    assert re.fullmatch(r"[a-z0-9_]+", PACKAGE.stem)


def test_every_endpoint_the_package_calls_is_served(devices, package):
    urls = [c["url"] for c in package["rest_command"].values()] + [r["resource"] for r in package["rest"]]
    paths = {urlparse(url).path for url in urls}
    bodies = {
        "/api/profile": {"slug": "cyberpunk"},
        "/api/power": {"on": True},
        "/api/masters": {"brightness": 0.5},
        "/api/lights": {"group": "strimer", "on": True},
    }
    assert paths == set(bodies) | {"/api/state"}
    with serving(devices) as srv:
        for path in paths - {"/api/state"}:
            status, _ = request(srv, "POST", path, bodies[path])
            assert status == 200, path
        state = api_state(srv)
    for attr in package["rest"][0]["sensor"][0]["json_attributes"]:
        assert attr in state, attr


def test_each_group_light_reads_and_flips_the_group_the_api_names(devices, package):
    lights = template_lights(package)
    with serving(devices) as srv:
        request(srv, "POST", "/api/lights", {"group": "strimer", "on": False})
        request(srv, "POST", "/api/lights", {"group": "pump", "brightness": 0.4})
        state = api_state(srv)
    groups = state["lights"]["groups"]
    by_group = {light["variables"]["group"]: light for light in lights.values() if "variables" in light}
    assert set(by_group) == set(groups)
    for group, light in by_group.items():
        assert render(light["state"], state, group=group) == groups[group]["on"]
        assert render(light["level"], state, group=group) == round(groups[group]["brightness"] * 255)
        assert render(light["availability"], state, group=group) is True
        for action in ("turn_on", "turn_off", "set_level"):
            call = light[action][0]
            assert call["action"] == "rest_command.podle_illuminate_light"
            assert render(call["data"]["scope"], state, group=group) == "group"
            assert render(call["data"]["id"], state, group=group) == group
    assert groups["strimer"]["on"] is False and groups["pump"]["brightness"] == 0.4


def test_the_light_script_scopes_a_group_or_a_device_as_the_api_does(devices, package):
    script = package["script"]["podleilluminate_light"]
    scope = script["sequence"][0]["data"]["scope"]
    with serving(devices) as srv:
        state = api_state(srv)
        for group in state["lights"]["groups"]:
            assert render(scope, state, light=group) == "group"
            status, _ = request(srv, "POST", "/api/lights", {"group": group, "on": True})
            assert status == 200
        for device in state["lights"]["devices"]:
            assert render(scope, state, light=device) == "device"
            status, _ = request(srv, "POST", "/api/lights", {"device": device, "on": True})
            assert status == 200


def test_the_profile_select_offers_what_the_pc_lists_and_names_no_profile_or_device(devices, package):
    """Profiles and devices come from the PC: the select's options are read from /api/state, so a new
    profiles/*.toml or devices.toml entry shows up with no edit here."""
    select = package["template"][0]["select"][0]
    assert isinstance(select["options"], str)
    with serving(devices) as srv:
        state = api_state(srv)
    assert render(select["options"], state) == state["profiles"] == list_profiles()

    strings: list[str] = []

    def collect(node):
        if isinstance(node, dict):
            for key, value in node.items():
                collect(key)
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)
        elif isinstance(node, str):
            strings.append(node)

    collect(package)
    for name in [*list_profiles(), *(device_id(d) for d in devices)]:
        assert not any(name in s for s in strings), name
