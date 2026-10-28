"""Reactions: small effects layered on top of any theme, driven by any signal.

A theme decides *what* the lights look like; reactions decide *how they respond*. A profile lists
reactions in order, and each one edits the rendered frame in place:

    [[reaction]]
    type = "intensity"        # module in this folder
    source = "level"          # any signal key: level, bass, beat, app.spotify, focus.discord, ...
    floor = 0.3               # plus that reaction's own options
    targets = ["fans"]        # optional: device kinds, roles or names (default: every device)

To add one, copy `intensity.py`, rename it, and change `apply`. It's picked up by file name.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Callable

from podle.config import Device
from podle.reactions.base import Reaction


def list_reactions() -> list[str]:
    return sorted(m.name for m in pkgutil.iter_modules(__path__) if not m.name.startswith("_") and m.name != "base")


def make_reaction(cfg: dict, devices: list[Device]) -> Reaction:
    kind = cfg.get("type")
    if kind not in list_reactions():
        raise ValueError(f"unknown reaction type {kind!r}; known: {', '.join(list_reactions())}")
    module = importlib.import_module(f"podle.reactions.{kind}")
    return module.REACTION(cfg, devices)


def compose(render: Callable, reactions: list[Reaction]) -> Callable:
    """Theme render followed by each reaction, as one render function."""
    if not reactions:
        return render

    def rendered_with_reactions(t, signals, params, out):
        render(t, signals, params, out)
        for r in reactions:
            r.apply(t, signals, out)

    return rendered_with_reactions
