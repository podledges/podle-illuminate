"""What Home Assistant may see and do with the fan screens, and the key that lets it.

The control site's picture endpoints answer this PC only. Home Assistant is another machine, so it gets its own
small set under `/api/ha/screens` (`podle.serve`): list names, play one library item on one screen, stop, and add
a file. It never gets a picture's bytes, a placement, a removal or a file path, and it needs the key below on
every request. Without a key file there is no such access at all.

The key file is one HTTP header line, `Authorization: Bearer <key>`: Home Assistant includes it as the headers of
its REST calls and hands the same file to curl for uploads. Trust boundary: `docs/screens.md`.
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

KEY_FILE = "podle_illuminate_screens.header"  # in state/, and under the same name in Home Assistant
KEY_BYTES = 32
_HEADER = re.compile(r"Authorization: (Bearer [A-Za-z0-9_-]{32,})\s*\Z")


def key_path() -> Path:
    from podle.config import home

    return home() / "state" / KEY_FILE


def create_key(path: Path) -> None:
    """Write a new key, replacing any old one, readable by this user only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as f:
        f.write(f"Authorization: Bearer {secrets.token_urlsafe(KEY_BYTES)}\n")
    os.replace(tmp, path)


def load_key(path: Path) -> str | None:
    """The `Authorization` value Home Assistant must send, or None when no key was made."""
    if not path.is_file():
        return None
    m = _HEADER.match(path.read_text(encoding="utf-8"))
    if m is None:
        raise ValueError(f"{path} is damaged; make a new key with `illuminate screens home-assistant --new`")
    return m.group(1)


def _by_name(items: list[dict], name: str, key: str) -> dict[str, dict]:
    """`items` under names a person can pick from: a repeated name gets the start of that item's own id."""
    out: dict[str, dict] = {}
    for item in items:
        label = item[name]
        while label in out:
            label = f"{label} ({item[key][-4:]})"
        out[label] = item
    return out


def _pictures(manager) -> dict[str, dict]:
    # Oldest first, so a new upload never renames a picture a scene already plays.
    return _by_name(manager.library.pictures()[::-1], "name", "id")


def _screens(state: dict) -> dict[str, dict]:
    return _by_name(state["screens"], "label", "serial")


def _find(items: dict[str, dict], name, what: str) -> dict:
    if not isinstance(name, str) or not name:
        raise ValueError(f"name the {what}")
    if name not in items:
        raise ValueError(f"no {what} named {name!r}")
    return items[name]


def view(manager) -> dict:
    """The screens and library by name: what each screen shows, and what can be played (newest first). Empty without screens."""
    if manager is None:
        return {"sending": False, "screens": {}, "pictures": []}
    state = manager.state()
    pictures = _pictures(manager)
    names = {p["id"]: name for name, p in pictures.items()}
    return {
        "sending": state["sending"],
        "screens": {
            name: {"mode": s["mode"], "picture": names.get(s["image"]), "error": s["error"]}
            for name, s in _screens(state).items()
        },
        "pictures": list(pictures)[::-1],
    }


def play(manager, screen, picture) -> None:
    serial = _find(_screens(manager.state()), screen, "screen")["serial"]
    manager.play(serial, _find(_pictures(manager), picture, "picture")["id"])


def stop(manager, screen=None) -> None:
    """Stop one screen, or every screen when none is named."""
    serials = None if screen is None else [_find(_screens(manager.state()), screen, "screen")["serial"]]
    manager.set_mode("off", serials)


def name_of(manager, picture_id: str) -> str:
    return next(name for name, p in _pictures(manager).items() if p["id"] == picture_id)
