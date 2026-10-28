"""Load the device map (`devices.toml`) and profiles (`profiles/*.toml`)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

KINDS = ("pump", "fans", "strimer")
_HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")


def home() -> Path:
    """Project root holding `devices.toml` and `profiles/`. Override with PODLE_HOME."""
    env = os.environ.get("PODLE_HOME")
    return Path(env) if env else Path(__file__).resolve().parents[2]


def hex_to_rgb(value: str) -> np.ndarray:
    """'#FF9ED8' -> float32 [255, 158, 216]."""
    m = _HEX.match(value.strip())
    if not m:
        raise ValueError(f"not a #RRGGBB colour: {value!r}")
    h = m.group(1)
    return np.array([int(h[i : i + 2], 16) for i in (0, 2, 4)], np.float32)


@dataclass(eq=False)
class Device:
    """One wireless device. LEDs are split into equal segments (fans or strimer rows).

    `pos[i]` is LED i's place within its segment in [0, 1): the angle around a ring (pump, fan),
    or the distance along a strimer (0 at one end, 1 at the other). `seg[i]` is the segment index.
    Themes use these instead of knowing each device's geometry.
    """

    name: str
    mac: str
    kind: str
    led_count: int
    role: str = ""
    segments: int = 1
    order: int = 0
    pos: np.ndarray = field(init=False, repr=False)
    seg: np.ndarray = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"{self.name}: kind must be one of {KINDS}, not {self.kind!r}")
        n, groups = self.led_count, self.segments
        if groups < 1 or n < 1 or n % groups:
            raise ValueError(f"{self.name}: led_count {n} must be a positive multiple of {groups}")
        per = n // groups
        i = np.arange(n)
        local = i % per
        self.seg = (i // per).astype(np.int32)
        if self.kind == "strimer":
            self.pos = (local / max(per - 1, 1)).astype(np.float32)
        else:
            self.pos = (local / per).astype(np.float32)

    @property
    def per_segment(self) -> int:
        return self.led_count // self.segments


def load_devices(path: Path | None = None) -> list[Device]:
    path = path or home() / "devices.toml"
    with open(path, "rb") as f:
        data = tomllib.load(f)
    devices = []
    for i, d in enumerate(data.get("device", [])):
        devices.append(
            Device(
                name=d["name"],
                mac=d.get("mac", ""),
                kind=d["kind"],
                led_count=int(d["led_count"]),
                role=d.get("role", ""),
                segments=int(d.get("segments", 1)),
                order=i,
            )
        )
    names = [d.name for d in devices]
    if len(set(names)) != len(names):
        raise ValueError(f"{path}: duplicate device names")
    if not devices:
        raise ValueError(f"{path}: no [[device]] entries")
    return devices


@dataclass
class Profile:
    slug: str
    name: str
    theme: str
    palette: dict[str, np.ndarray]
    params: dict
    signals: list[str]
    fps: float = 30.0
    reactions: list[dict] = field(default_factory=list)
    wireless: dict = field(default_factory=dict)  # [wireless]: targets, refresh_s, beats, frames_per_beat
    lcd: dict = field(default_factory=dict)  # [lcd]: HydroShift screen settings (opt-in)


def profiles_dir() -> Path:
    return home() / "profiles"


def list_profiles() -> list[str]:
    return sorted(p.stem for p in profiles_dir().glob("*.toml"))


def load_profile(name_or_path: str | Path) -> Profile:
    path = Path(name_or_path)
    if path.suffix != ".toml":
        path = profiles_dir() / f"{name_or_path}.toml"
    if not path.is_file():
        raise FileNotFoundError(f"no profile {name_or_path!r} (looked for {path})")
    with open(path, "rb") as f:
        data = tomllib.load(f)
    if "theme" not in data:
        raise ValueError(f"{path}: missing 'theme'")
    fps = float(data.get("fps", 30))
    if fps <= 0:
        raise ValueError(f"{path}: fps must be positive")
    return Profile(
        slug=path.stem,
        name=data.get("name", path.stem),
        theme=data["theme"],
        palette={k: hex_to_rgb(v) for k, v in data.get("palette", {}).items()},
        params=dict(data.get("params", {})),
        signals=list(data.get("signals", ["clock"])),
        fps=fps,
        reactions=[dict(r) for r in data.get("reaction", [])],
        wireless=dict(data.get("wireless", {})),
        lcd=dict(data.get("lcd", {})),
    )
