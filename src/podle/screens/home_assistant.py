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
import sys
from pathlib import Path

KEY_FILE = "podle_illuminate_screens.header"  # in state/, and under the same name in Home Assistant
KEY_BYTES = 32
_HEADER = re.compile(r"Authorization: (Bearer [A-Za-z0-9_-]{32,})\s*\Z")
_PRIVATE = re.compile(r"[\\/]|[0-9A-Fa-f]{8,}")  # a path, a USB serial or a library id
SCREEN_ERROR = "the PC could not show it; the control site there says why"
PC_ERROR = "the PC could not do that; its `illuminate serve` window says why"


class Refused(ValueError):
    """A refusal written for Home Assistant: fixed words, names and what the caller sent."""


def public_error(e: Exception) -> str:
    """What Home Assistant is told about `e`. Anything that may hold private detail stays on this PC."""
    if isinstance(e, Refused) or (isinstance(e, ValueError) and not _PRIVATE.search(str(e))):
        return str(e)
    print(f"home assistant screens: {type(e).__name__}: {e}", file=sys.stderr)
    return PC_ERROR


def key_path() -> Path:
    from podle.config import home

    return home() / "state" / KEY_FILE


def create_key(path: Path) -> None:
    """Write a new key, replacing any old one.

    Mode 0600 keeps it to this user on POSIX. Windows ignores that, so there the folder's permissions protect it.
    """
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


def name_of(picture: dict) -> str:
    """A picture's lasting name: no upload or removal of another picture changes it."""
    return f"{picture['name']} ({picture['id'][:8]})"


def _pictures(manager) -> dict[str, dict]:
    return {name_of(p): p for p in manager.library.pictures()}


def _screens(state: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for screen in state["screens"]:
        label = screen["label"]
        while label in out:
            label = f"{label} ({screen['index']})"
        out[label] = screen
    return out


def _find(items: dict[str, dict], name, what: str) -> dict:
    if not isinstance(name, str) or not name:
        raise Refused(f"name the {what}")
    if name not in items:
        raise Refused(f"no {what} named {name!r}")
    return items[name]


def _picture(manager, name) -> dict:
    """By lasting name, or by the bare name while only one picture has it."""
    pictures = _pictures(manager)
    named = [full for full, p in pictures.items() if p["name"] == name]
    if named and name not in pictures:
        if len(named) > 1:
            raise Refused(f"more than one picture is named {name!r}: use {' or '.join(named)}")
        return pictures[named[0]]
    return _find(pictures, name, "picture")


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
            name: {"mode": s["mode"], "picture": names.get(s["image"]), "error": s["error"] and SCREEN_ERROR}
            for name, s in _screens(state).items()
        },
        "pictures": list(pictures),
    }


def play(manager, screen, picture) -> None:
    serial = _find(_screens(manager.state()), screen, "screen")["serial"]
    manager.play(serial, _picture(manager, picture)["id"])


def stop(manager, screen) -> None:
    manager.set_mode("off", [_find(_screens(manager.state()), screen, "screen")["serial"]])
