"""Load the device map (`devices.toml`) and profiles (`profiles/*.toml`)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

import numpy as np

from podle.screens import frame as tl_frame
from podle.screens import h2s_frame
from podle.screens.placement import DEFAULT as DEFAULT_PLACEMENT
from podle.screens.placement import Placement

KINDS = ("pump", "fans", "strimer")
REACT_MODES = ("off", "music", "voice")  # what the lights react to; see podle.reactivity
# Profiles that were merged: the old name, what it is now, and the mode that looks as it did. Home
# Assistant scenes and shortcuts keep working; only the new name is listed.
OLD_NAMES = {
    "sakura-frost": ("sakura", "off"),
    "sakura-music": ("sakura", "music"),
    "sakura-hydroshift": ("sakura", "music"),
}
POSITIONS = ("rear", "side", "bottom")  # where a fan group sits; the control site draws exactly these
DEVICE_SCREEN_KINDS = ("h2s",)  # opt-in LCD models declared on a [[device]] entry
_HEX = re.compile(r"^#([0-9a-fA-F]{6})\Z")  # the one colour form the palette rewriter can write back
_COLOR_LINE = re.compile(r'^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)(["\'])#([0-9A-Fa-f]{6})\4(.*)$')  # TOML bare key


def home() -> Path:
    """Project root holding `devices.toml` and `profiles/`. Override with PODLE_HOME."""
    env = os.environ.get("PODLE_HOME")
    return Path(env) if env else Path(__file__).resolve().parents[2]


def hex_to_rgb(value: str) -> np.ndarray:
    """'#FF9ED8' -> float32 [255, 158, 216]."""
    m = _HEX.match(value) if isinstance(value, str) else None
    if not m:
        raise ValueError(f"not a #RRGGBB colour: {value!r}")
    h = m.group(1)
    return np.array([int(h[i : i + 2], 16) for i in (0, 2, 4)], np.float32)


def rgb_to_hex(rgb) -> str:
    """float32 [255, 158, 216] -> '#FF9ED8'."""
    return "#" + "".join(f"{int(c):02X}" for c in rgb)


class PaletteRewriteError(ValueError):
    """A profile's [palette] section isn't the simple quoted-hex form this rewriter understands."""


def _is_table(line: str) -> bool:
    return line.lstrip().startswith("[")


def _palette_header(line: str) -> bool:
    body = line.strip()
    if not body.startswith("[palette]"):
        return False
    rest = body[len("[palette]") :].strip()
    return rest == "" or rest.startswith("#")


def _newline(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    return "\n" if line.endswith("\n") else ""


def update_palette_text(text: str, colors: dict[str, str]) -> str:
    """Rewrite the given `[palette]` colours in place, keeping every other line, comment, and key.

    Each colour must already be a `key = "#RRGGBB"` (or single-quoted) line in a `[palette]` table;
    raises `PaletteRewriteError` instead of guessing when a value is in any other TOML form.
    """
    if not colors:
        return text
    try:
        tomllib.loads(text)  # refuse to touch a file we can't parse; the rewrite itself is line-based
    except tomllib.TOMLDecodeError as e:
        raise PaletteRewriteError(f"profile is not valid TOML: {e}") from e
    lines = text.splitlines(keepends=True)
    header = next((i for i, line in enumerate(lines) if _palette_header(line)), None)
    if header is None:
        raise PaletteRewriteError("no [palette] table found; refusing to rewrite")
    end = next((i for i in range(header + 1, len(lines)) if _is_table(lines[i])), len(lines))
    rows: dict[str, tuple[int, re.Match]] = {}
    for i in range(header + 1, end):
        m = _COLOR_LINE.match(lines[i].rstrip("\r\n"))
        if m:
            rows[m.group(2)] = (i, m)
    missing = sorted(key for key in colors if key not in rows)
    if missing:
        raise PaletteRewriteError(
            f"palette colour(s) {', '.join(missing)} aren't simple \"#RRGGBB\" lines; refusing to rewrite"
            ' - each needs a bare key and a quoted "#RRGGBB" value in the profile file, then save again'
        )
    for key, value in colors.items():
        i, m = rows[key]
        hexpart = _HEX.match(value)
        if not hexpart:
            raise PaletteRewriteError(
                f'palette colour {key} is {value!r}, not a "#RRGGBB" value; refusing to rewrite'
            )
        lines[i] = (
            f"{m.group(1)}{key}{m.group(3)}{m.group(4)}#{hexpart.group(1).upper()}{m.group(4)}{m.group(6)}"
            f"{_newline(lines[i])}"
        )
    return "".join(lines)


def save_profile_palette(slug: str, colors: dict[str, str]) -> None:
    """Overwrite only the `[palette]` colours in `profiles/<slug>.toml`; every other line stays.

    Always write LF. These files are committed, and a Windows save must not rewrite every line
    just because the process default is CRLF.
    """
    path = profiles_dir() / f"{slug}.toml"
    if not path.is_file():
        raise FileNotFoundError(f"no profile file {slug!r} to save")
    if not colors:
        return
    text = path.read_bytes().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    updated = update_palette_text(text, colors)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_bytes(updated.encode("utf-8"))
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def fan_id(label: str) -> str:
    """'rear LCD' -> 'rear-lcd'. The id the control site and the API address one fan by."""
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    if not slug:
        raise ValueError(f"fan label {label!r} has no letters or digits to make an id from")
    return slug


def device_id(device: "Device") -> str:
    """'24-pin strimer' -> '24-pin-strimer'. The id the API and Home Assistant address one device by."""
    slug = re.sub(r"[^a-z0-9]+", "-", device.name.lower()).strip("-")
    if not slug:
        raise ValueError(f"device name {device.name!r} has no letters or digits to make an id from")
    return slug


@dataclass(eq=False)
class Device:
    """One wireless device. LEDs are split into equal segments (fans or strimer rows).

    `pos[i]` is LED i's place within its segment in [0, 1): the angle around a ring (pump, fan),
    or the distance along a strimer (0 at one end, 1 at the other). `seg[i]` is the segment index.
    Themes use these instead of knowing each device's geometry.

    A fan group also carries `position` (where it sits in the case) and one `fans` label per
    segment, so a single fan can be named and lit on its own.
    """

    name: str
    mac: str
    kind: str
    led_count: int
    role: str = ""
    segments: int = 1
    position: str = ""
    fans: list[str] = field(default_factory=list)
    order: int = 0
    screen_kind: str = ""
    pos: np.ndarray = field(init=False, repr=False)
    seg: np.ndarray = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"{self.name}: kind must be one of {KINDS}, not {self.kind!r}")
        if self.screen_kind:
            if self.screen_kind not in DEVICE_SCREEN_KINDS:
                raise ValueError(
                    f"{self.name}: screen_kind must be one of {DEVICE_SCREEN_KINDS}, not {self.screen_kind!r}"
                )
            if self.kind != "pump":
                raise ValueError(f"{self.name}: only a 'pump' device can set screen_kind")
        n, groups = self.led_count, self.segments
        if groups < 1 or n < 1 or n % groups:
            raise ValueError(f"{self.name}: led_count {n} must be a positive multiple of {groups}")
        if self.fans and len(self.fans) != groups:
            raise ValueError(f"{self.name}: {len(self.fans)} fan labels for {groups} segments")
        if self.fans and self.kind != "fans":
            raise ValueError(f"{self.name}: only a 'fans' device can have fan labels")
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

    def fan_labels(self) -> list[str]:
        """One label per segment, exactly as `devices.toml` names them. Only a fan group has any."""
        return list(self.fans) if self.kind == "fans" else []

    def fan_slice(self, segment: int) -> slice:
        """The LEDs of one fan. Segment-major, so each fan's LEDs are contiguous."""
        if not 0 <= segment < self.segments:
            raise ValueError(f"{self.name}: no segment {segment} (it has {self.segments})")
        per = self.per_segment
        return slice(segment * per, (segment + 1) * per)

    def selectors(self) -> set[str]:
        """Tokens a target or exclusion list may name this device by. An unset role is not one."""
        return {self.name, self.kind, self.role} - {""}


def load_devices(path: Path | None = None) -> list[Device]:
    path = path or home() / "devices.toml"
    with open(path, "rb") as f:
        data = tomllib.load(f)
    devices = []
    for i, d in enumerate(data.get("device", [])):
        if d["kind"] == "fans":
            if d.get("position") not in POSITIONS:
                raise ValueError(
                    f"{path}: fan device {d['name']!r} has position {d.get('position')!r}; "
                    f"a fan group must sit at one of: {', '.join(POSITIONS)}"
                )
            if not d.get("fans"):
                raise ValueError(
                    f"{path}: fan device {d['name']!r} must name every one of its fans in `fans`, "
                    "one label per segment"
                )
        devices.append(
            Device(
                name=d["name"],
                mac=d.get("mac", ""),
                kind=d["kind"],
                led_count=int(d["led_count"]),
                role=d.get("role", ""),
                segments=int(d.get("segments", 1)),
                position=d.get("position", ""),
                fans=[str(f) for f in d.get("fans", [])],
                order=i,
                screen_kind=str(d.get("screen_kind", "")).strip(),
            )
        )
    names = [d.name for d in devices]
    if len(set(names)) != len(names):
        raise ValueError(f"{path}: duplicate device names")
    dids = [device_id(d) for d in devices]
    if len(set(dids)) != len(dids):
        raise ValueError(f"{path}: two devices share an id; give every device a name of its own")
    ids = [fan_id(label) for d in devices for label in d.fan_labels()]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path}: two fans share an id; give every fan its own label")
    if not devices:
        raise ValueError(f"{path}: no [[device]] entries")
    return devices


@dataclass(frozen=True)
class ScreenSpec:
    """Immutable hardware capabilities for one screen model."""

    kind: str
    shape: str  # "circle" or "square"
    size: int  # panel edge in pixels
    modes: tuple[str, ...]  # allowed modes for this target
    max_jpeg: int  # upper JPEG byte budget for one still frame


SCREEN_SPECS: dict[str, ScreenSpec] = {
    "tl": ScreenSpec("tl", "circle", tl_frame.SIZE, ("off", "photo", "identify", "stats"), tl_frame.MAX_JPEG),
    "h2s": ScreenSpec("h2s", "square", h2s_frame.SIZE, ("off", "photo"), h2s_frame.MAX_JPEG),
}


@dataclass(frozen=True)
class Screen:
    """One LCD screen target, keyed by a stable identifier in `serial`.

    For TL Wireless fan screens (`kind == "tl"`), `serial` is the USB serial from `devices.toml`.
    For a HydroShift II LCD-S cooler (`kind == "h2s"`), `serial` is a stable logical key derived
    from the pump's MAC (`H2S-<MAC>`), while `usb_serial` holds the optional local USB serial pin
    from `state/screens.toml` (`[h2s] serial = "..."`).

    `image` is the picture it shows in photo mode, chosen on this PC (`screen_image`, or a pick in the
    site's picture library, `podle.screens.library.chosen`), or None. `image_id` names that library
    picture, and `placement` is where the picture sits on the screen.
    """

    serial: str
    label: str
    image: Path | None = None
    index: int = 0
    image_id: str | None = None
    placement: Placement = DEFAULT_PLACEMENT
    kind: str = "tl"
    usb_serial: str | None = None

    @property
    def spec(self) -> ScreenSpec:
        return SCREEN_SPECS[self.kind]


_SERIAL = re.compile(r"^[0-9A-F]{8,32}\Z")
_H2S_USB_SERIAL = re.compile(r"^[0-9A-Za-z._-]{4,64}\Z")
_MAC_HEX = re.compile(r"^[0-9A-Fa-f]{12}\Z")
SCREEN_SETTINGS = "screens.toml"  # in state/, git-ignored: this PC's own picture, never committed
COOLER_SCREEN_LABEL = "CPU cooler"


def local_path(value: str, base: Path) -> Path:
    """A path from a settings file: absolute as written (a Windows "C:\\..." path too), else from `base`."""
    p = Path(value)
    return p if p.is_absolute() or PureWindowsPath(value).is_absolute() else base / p


def screen_image(override: str | Path | None = None) -> Path | None:
    """The picture the screens show: `override` (a --image flag), else `image` in
    `state/screens.toml`, else None. Personal pictures stay on the PC; nothing in Git names one.
    """
    if override is not None:
        if not str(override).strip():
            raise ValueError("--image needs a file path")
        return Path(override)
    path = home() / "state" / SCREEN_SETTINGS
    if not path.is_file():
        return None
    with open(path, "rb") as f:
        data = tomllib.load(f)
    value = data.get("image")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path}: image must be a file path")
    return local_path(value, path.parent)


def load_screens(path: Path | None = None, image: Path | None = None) -> list[Screen]:
    """The `[[screen]]` entries of `devices.toml`, in file order, each showing `image` in photo mode."""
    path = path or home() / "devices.toml"
    with open(path, "rb") as f:
        data = tomllib.load(f)
    if "screens" in data or any("image" in s for s in data.get("screen", [])):
        raise ValueError(
            f"{path}: the screens' picture is chosen on this PC (--image or state/{SCREEN_SETTINGS}), "
            "not in devices.toml"
        )
    screens = []
    for n, s in enumerate(data.get("screen", []), 1):
        serial = str(s.get("serial", "")).upper()
        if not _SERIAL.match(serial):
            raise ValueError(f"{path}: screen serial {s.get('serial')!r} is not a USB serial (hex digits)")
        label = str(s.get("label", "")).strip()
        if not label:
            raise ValueError(f"{path}: screen {serial} needs a label")
        screens.append(Screen(serial=serial, label=label, image=image, index=n))
    serials = [s.serial for s in screens]
    if len(set(serials)) != len(serials):
        raise ValueError(f"{path}: two [[screen]] entries share a serial")
    return screens


def h2s_logical_serial(mac: str) -> str:
    """Stable uppercase logical key for a HydroShift II LCD-S screen, separate from any USB serial."""
    clean = re.sub(r"[:-]", "", mac.strip())
    if not _MAC_HEX.match(clean):
        raise ValueError(f"HydroShift MAC {mac!r} is not 12 hex digits")
    return f"H2S-{clean.upper()}"


def h2s_usb_serial() -> str | None:
    """The locally measured USB serial pin for the HydroShift LCD from `state/screens.toml` (`[h2s]`).

    Read independently of `screen_image()`. Returns None when the file, table or serial is absent.
    """
    settings = home() / "state" / SCREEN_SETTINGS
    if not settings.is_file():
        return None
    with open(settings, "rb") as f:
        data = tomllib.load(f)
    section = data.get("h2s")
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError(f"{settings}: [h2s] must be a table")
    value = section.get("serial")
    if value is None:
        return None
    if not isinstance(value, str) or not _H2S_USB_SERIAL.match(value.strip()):
        raise ValueError(f"{settings}: [h2s].serial must be a non-empty USB serial string")
    return value.strip().upper()


def media_screens(path: Path | None = None, image: Path | None = None) -> list[Screen]:
    """Every media-capable screen from `devices.toml`: TL fan screens, plus one configured H2S cooler if declared."""
    screens = load_screens(path, image=image)
    devices = load_devices(path)
    h2s_devs = [d for d in devices if d.screen_kind == "h2s"]
    if len(h2s_devs) > 1:
        src = path or home() / "devices.toml"
        raise ValueError(f"{src}: at most one [[device]] may set screen_kind = 'h2s'")
    if not h2s_devs:
        return screens
    dev = h2s_devs[0]
    logical = h2s_logical_serial(dev.mac)
    if any(s.label == COOLER_SCREEN_LABEL for s in screens):
        src = path or home() / "devices.toml"
        raise ValueError(f"{src}: a [[screen]] already uses label {COOLER_SCREEN_LABEL!r}")
    screens.append(
        Screen(
            serial=logical,
            label=COOLER_SCREEN_LABEL,
            image=image,
            index=len(screens) + 1,
            kind="h2s",
            usb_serial=h2s_usb_serial(),
        )
    )
    return screens


@dataclass
class Profile:
    slug: str
    name: str
    theme: str
    palette: dict[str, np.ndarray]
    params: dict
    signals: list[str]
    fps: float = 30.0
    reactions: list[dict] = field(default_factory=list)  # [[reaction]]: with music
    voice: list[dict] = field(default_factory=list)  # [[voice]]: with a voice agent
    react: str = "off"  # the mode it starts in
    wireless: dict = field(default_factory=dict)  # [wireless]: targets, refresh_s, beats, frames_per_beat; [wireless.<mode>] overrides
    lcd: dict = field(default_factory=dict)  # [lcd]: HydroShift screen settings (opt-in)


def profiles_dir() -> Path:
    return home() / "profiles"


def list_profiles() -> list[str]:
    return sorted(p.stem for p in profiles_dir().glob("*.toml"))


def current_name(slug: str) -> tuple[str, str | None]:
    """(slug, None), or for a merged profile's old name what it is now and the mode that name asks for."""
    if slug in OLD_NAMES and not (profiles_dir() / f"{slug}.toml").is_file():
        return OLD_NAMES[slug]
    return slug, None


def load_profile(name_or_path: str | Path) -> Profile:
    name_or_path, asked = current_name(str(name_or_path))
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
    signals = list(data.get("signals", ["clock"]))
    reactions = [dict(r) for r in data.get("reaction", [])]
    # Without `react`, a profile that listens to sound starts with it on, any other one without.
    listens = bool(reactions) or any(s in ("audio", "fake_audio", "app_audio") for s in signals)
    react = asked or data.get("react", "music" if listens else "off")
    if react not in REACT_MODES:
        raise ValueError(f"{path}: react must be one of {', '.join(REACT_MODES)}, not {react!r}")
    palette = {}
    for key, value in data.get("palette", {}).items():
        try:
            palette[key] = hex_to_rgb(value)
        except ValueError as e:
            raise ValueError(f'{path}: palette colour {key!r} must be a quoted "#RRGGBB" value: {e}') from e
    return Profile(
        slug=path.stem,
        name=data.get("name", path.stem),
        theme=data["theme"],
        palette=palette,
        params=dict(data.get("params", {})),
        signals=signals,
        fps=fps,
        reactions=reactions,
        voice=[dict(r) for r in data.get("voice", [])],
        react=react,
        wireless=dict(data.get("wireless", {})),
        lcd=dict(data.get("lcd", {})),
    )
