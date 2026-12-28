"""Themes: one module per theme, each exposing `render(t, signals, params, out)`.

Optional module attributes:
- PALETTE: {name: "#RRGGBB"} defaults, overridden by the profile's [palette].
- DEFAULTS: {param: value} defaults, overridden by the profile's [params].
- REST: the signals a theme that listens to sound is given while music is off ({} for none).
  Defining it says the theme reacts by itself, so no default music reaction is added on top.
"""

from __future__ import annotations

import importlib
import pkgutil
from types import ModuleType

from podle.config import Device, hex_to_rgb


def list_themes() -> list[str]:
    return sorted(m.name for m in pkgutil.iter_modules(__path__) if not m.name.startswith("_"))


def load_theme(name: str) -> ModuleType:
    if name not in list_themes():
        raise ValueError(f"unknown theme {name!r}; known: {', '.join(list_themes())}")
    mod = importlib.import_module(f"{__name__}.{name}")
    if not callable(getattr(mod, "render", None)):
        raise TypeError(f"theme {name!r} has no render(t, signals, params, out)")
    return mod


def build_params(
    theme: ModuleType,
    devices: list[Device],
    palette: dict | None = None,
    params: dict | None = None,
) -> dict:
    """Theme defaults + profile overrides, plus `palette` (float32 RGB arrays) and `devices`."""
    out = dict(getattr(theme, "DEFAULTS", {}))
    out.update(params or {})
    pal = {k: hex_to_rgb(v) for k, v in getattr(theme, "PALETTE", {}).items()}
    pal.update(palette or {})
    out["palette"] = pal
    out["devices"] = {d.name: d for d in devices}
    return out
