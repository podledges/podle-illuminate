"""The fan screens' picture library and each screen's pick, kept on this PC under `state/screen-images/`.

`state/` is git-ignored, so nothing here is ever committed: not the pictures, not their names.

* Pictures added in the control site are checked (a JPEG, PNG or WebP still, a sane size), turned
  upright by their EXIF rotation, stripped of every other EXIF field, scaled so their shorter side
  is at most `STORE_SIDE`, and stored as `<id>.jpg`, where `<id>` is 16 hex digits of the upload's
  SHA-256. A small `<id>.thumb.jpg` feeds the site's gallery. The upload's file name is kept only
  as a label in `index.json`; it never becomes a path.
* `picks.json` says which picture each screen shows and where it sits on it (`Placement`).

Precedence when a screen shows Photo (`chosen`): `--image` on the command line, for every screen
and at the default fit; else that screen's pick; else `image` in `state/screens.toml`.
Format and commands: `docs/screens.md`.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import threading
import time
from dataclasses import replace
from pathlib import Path

from podle.screens.placement import DEFAULT, Placement

FOLDER = "screen-images"  # in state/
MAX_UPLOAD = 25 << 20  # bytes
MIN_SIDE = 64  # pixels: anything smaller is not a picture worth a screen
MAX_PIXELS = 64_000_000  # as podle.screens.render.MAX_SOURCE_PIXELS
MAX_SIDE = 65_000  # pixels: JPEG, which the library stores, cannot hold more than 65,500
MAX_PICTURES = 200
STORE_SIDE = 1600  # the stored copy's shorter side: sharp at 4x zoom on a 400 px screen
THUMB_SIDE = 400  # the gallery's and the drag preview's copy
FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
_ID = re.compile(r"^[0-9a-f]{16}\Z")
_UNSAFE = re.compile(r"[^\w .()\-]+")


def library_root() -> Path:
    from podle.config import home

    return home() / "state" / FOLDER


def valid_id(value) -> bool:
    return isinstance(value, str) and bool(_ID.match(value))


def _label(filename: str | None) -> str:
    """A display name from an upload's file name: no folders, no odd characters, at most 60 long."""
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    stem = _UNSAFE.sub(" ", stem).strip()[:60].strip()
    return stem or "picture"


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def check_upload(data: bytes):
    """Decode an uploaded picture, or raise ValueError saying what is wrong with it. Returns a PIL image."""
    from PIL import Image, UnidentifiedImageError

    if not data:
        raise ValueError("the upload is empty")
    if len(data) > MAX_UPLOAD:
        raise ValueError(f"the picture is larger than {MAX_UPLOAD >> 20} MB")
    try:
        im = Image.open(io.BytesIO(data))
    except UnidentifiedImageError:
        raise ValueError("not a picture: send a JPEG, PNG or WebP file") from None
    except Image.DecompressionBombError:
        raise ValueError(f"the picture has more than {MAX_PIXELS} pixels") from None
    except (OSError, SyntaxError) as e:
        raise ValueError(f"the picture could not be read: {e}") from None
    if im.format not in FORMATS:
        raise ValueError(f"{im.format or 'that'} pictures are not supported: send a JPEG, PNG or WebP file")
    if getattr(im, "n_frames", 1) > 1:
        raise ValueError("animated pictures are not supported: send a still JPEG, PNG or WebP")
    w, h = im.size
    if w < MIN_SIDE or h < MIN_SIDE:
        raise ValueError(f"the picture is {w}x{h}; at least {MIN_SIDE}x{MIN_SIDE} pixels")
    if w * h > MAX_PIXELS:
        raise ValueError(f"the picture is {w}x{h}; at most {MAX_PIXELS} pixels")
    if max(w, h) > MAX_SIDE:
        raise ValueError(f"the picture is {w}x{h}; its longer side is at most {MAX_SIDE} pixels")
    try:
        im.load()
    except (OSError, SyntaxError) as e:  # truncated or corrupt data behind a valid header
        raise ValueError(f"the picture could not be read: {e}") from None
    return im


def _flatten(im):
    """Upright, RGB, any transparency over the screens' background colour."""
    from PIL import Image, ImageOps

    from podle.screens.render import BACKGROUND

    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        base = Image.new("RGB", rgba.size, BACKGROUND)
        base.paste(rgba, mask=rgba.getchannel("A"))
        return base
    return im.convert("RGB")


def _shrunk(im, side: int):
    from PIL import Image

    w, h = im.size
    if min(w, h) <= side:
        return im
    k = side / min(w, h)
    return im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.Resampling.LANCZOS)


def _jpeg(im, quality: int) -> bytes:
    out = io.BytesIO()
    im.save(out, "JPEG", quality=quality)  # no exif= : nothing from the original file's metadata survives
    return out.getvalue()


class ScreenLibrary:
    """The pictures and picks under `root` (normally `state/screen-images/`). Thread-safe."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else library_root()
        self._lock = threading.Lock()

    # -- pictures --------------------------------------------------------------------
    def _index(self) -> dict:
        path = self.root / "index.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in data.items() if valid_id(k) and isinstance(v, dict)} if isinstance(data, dict) else {}

    def pictures(self) -> list[dict]:
        """Every stored picture, newest first: id, name, width, height."""
        with self._lock:
            index = self._index()
        out = []
        for pid, meta in index.items():
            if not (self.root / f"{pid}.jpg").is_file():
                continue
            out.append({
                "id": pid,
                "name": str(meta.get("name", "picture")),
                "width": int(meta.get("width", 0)),
                "height": int(meta.get("height", 0)),
                "added": float(meta.get("added", 0)),
            })
        out.sort(key=lambda p: (-p["added"], p["id"]))
        return out

    def add(self, data: bytes, filename: str | None = None) -> dict:
        """Check, normalise and store an uploaded picture. The same upload twice is stored once."""
        im = _flatten(check_upload(data))
        pid = hashlib.sha256(data).hexdigest()[:16]
        stored = _shrunk(im, STORE_SIDE)
        full, thumb = _jpeg(stored, 92), _jpeg(_shrunk(stored, THUMB_SIDE), 85)
        with self._lock:
            index = self._index()
            if pid not in index and len(index) >= MAX_PICTURES:
                raise ValueError(f"the library holds at most {MAX_PICTURES} pictures; remove one first")
            self.root.mkdir(parents=True, exist_ok=True)
            _write_atomic(self.root / f"{pid}.jpg", full)
            _write_atomic(self.root / f"{pid}.thumb.jpg", thumb)
            meta = index.get(pid) or {"name": _label(filename), "added": time.time()}
            meta.update(width=stored.width, height=stored.height)
            index[pid] = meta
            self._save_index(index)
        return {"id": pid, "name": meta["name"], "width": stored.width, "height": stored.height, "added": meta["added"]}

    def remove(self, pid: str) -> None:
        if not valid_id(pid):
            raise ValueError("not a library picture id")
        with self._lock:
            index = self._index()
            if pid not in index:
                raise ValueError(f"no picture {pid} in the library")
            users = [s for s, p in self._picks().items() if p.get("image") == pid]
            if users:
                raise ValueError(f"screen {', '.join(users)} shows that picture; pick another for it first")
            del index[pid]
            self._save_index(index)
            for name in (f"{pid}.jpg", f"{pid}.thumb.jpg"):
                try:
                    (self.root / name).unlink()
                except FileNotFoundError:
                    pass

    def path(self, pid: str, thumb: bool = False) -> Path:
        """The stored file for a picture id; a malformed or unknown id is refused, never resolved."""
        if not valid_id(pid):
            raise ValueError("not a library picture id")
        p = self.root / (f"{pid}.thumb.jpg" if thumb else f"{pid}.jpg")
        if not p.is_file():
            raise FileNotFoundError(f"no picture {pid} in the library")
        return p

    def _save_index(self, index: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        _write_atomic(self.root / "index.json", json.dumps(index, indent=1, sort_keys=True).encode())

    # -- picks -----------------------------------------------------------------------
    def _picks(self) -> dict:
        path = self.root / "picks.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ValueError(f"{path} is damaged ({e}); fix or delete it to start the picks afresh") from None
        if not isinstance(data, dict):
            raise ValueError(f"{path}: expected an object of screen serial to pick")
        return data

    def picks(self) -> dict[str, tuple[str | None, Placement]]:
        """Each screen's saved pick: serial -> (library picture id or None, placement)."""
        with self._lock:
            data = self._picks()
        out = {}
        for serial, p in data.items():
            if not isinstance(p, dict):
                continue
            pid = p.get("image")
            try:
                placement = Placement.parse(p.get("placement"))
            except (TypeError, ValueError):
                placement = DEFAULT  # a hand-damaged placement falls back to the plain fit
            out[str(serial).upper()] = (pid if valid_id(pid) else None, placement)
        return out

    def save_pick(self, serial: str, pid: str | None, placement: Placement) -> None:
        with self._lock:
            if pid is not None and (pid not in self._index() or not (self.root / f"{pid}.jpg").is_file()):
                raise FileNotFoundError(f"no picture {pid} in the library")
            data = self._picks()
            kept = data.get(serial)
            if pid is None and isinstance(kept, dict) and kept.get("image"):
                return  # a file picture (--image) never replaces a library pick
            data[serial] = {"image": pid, "placement": placement.as_dict()}
            self.root.mkdir(parents=True, exist_ok=True)
            _write_atomic(self.root / "picks.json", json.dumps(data, indent=1, sort_keys=True).encode())


def chosen(screens: list, override: Path | None = None, library: ScreenLibrary | None = None) -> list:
    """`screens` (podle.config.Screen) with the picture and placement each shows in Photo mode.

    `override` (a --image flag) wins for every screen, at the default fit. Otherwise a screen's
    pick wins, and a screen with no picked picture keeps the one it came with (state/screens.toml).
    """
    if override is not None:
        return [replace(s, image=Path(override), image_id=None, placement=DEFAULT) for s in screens]
    library = library or ScreenLibrary()
    picks = library.picks()
    out = []
    for s in screens:
        pid, placement = picks.get(s.serial, (None, DEFAULT))
        if pid is not None:
            out.append(replace(s, image=library.root / f"{pid}.jpg", image_id=pid, placement=placement))
        else:
            out.append(replace(s, placement=placement))
    return out
