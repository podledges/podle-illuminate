"""The screens' picture library and each screen's pick, kept on this PC under `state/screen-images/`.

`state/` is git-ignored, so nothing here is ever committed: not the pictures, not their names.

* Pictures are checked (a JPEG, PNG or WebP still, GIF, MP4 or MOV, a sane size), turned
  upright by their EXIF rotation, stripped of every other EXIF field, scaled so their shorter side
  is at most `STORE_SIDE`, and stored as `<id>.jpg`, where `<id>` is 16 hex digits of the upload's
  SHA-256. A small `<id>.thumb.jpg` feeds the site's gallery. The upload's file name is kept only
  as a label in `index.json`; it never becomes a path. Clips also keep a bounded JPEG loop in `<id>.zip`.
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
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from podle.launch import write_atomic as _write_atomic
from podle.screens import Refused, clips
from podle.screens.placement import DEFAULT, Placement

FOLDER = "screen-images"  # in state/
MAX_UPLOAD = 25 << 20  # bytes: a still
MAX_CLIP_UPLOAD = 100 << 20  # bytes: a GIF or video, trimmed to its first 10 s on upload
MIN_SIDE = 64  # pixels: anything smaller is not a picture worth a screen
MAX_PIXELS = 64_000_000  # as podle.screens.render.MAX_SOURCE_PIXELS
MAX_SIDE = 65_000  # pixels: JPEG, which the library stores, cannot hold more than 65,500
MAX_PICTURES = 200
STORE_SIDE = 1600  # the stored copy's shorter side: sharp at 4x zoom on a 400 px screen
THUMB_SIDE = 400  # the gallery's and the drag preview's copy
FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
UPLOAD_TYPES = frozenset({*FORMATS.values(), "image/gif", "video/mp4", "video/quicktime", "application/octet-stream"})
ACCEPT = ",".join(sorted(UPLOAD_TYPES - {"application/octet-stream"}))


def check_upload_type(header: str | None) -> None:
    """Refuse an upload whose Content-Type is not one of `UPLOAD_TYPES` (parameters ignored)."""
    if (header or "").split(";", 1)[0].strip().lower() not in UPLOAD_TYPES:
        raise Refused("send a JPEG, PNG, WebP, GIF, MP4 or MOV file")


def spool(rfile, n: int):
    """Copy exactly `n` request-body bytes into a rewound temporary file, never holding the body whole in memory."""
    import tempfile

    out = tempfile.TemporaryFile()
    try:
        left = n
        while left:
            chunk = rfile.read(min(65536, left))
            if not chunk:
                raise Refused("the upload was cut short")
            out.write(chunk)
            left -= len(chunk)
        out.seek(0)
    except BaseException:
        out.close()
        raise
    return out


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


@contextmanager
def _metadata_lock(root: Path):
    """Serialize read-modify-replace across serve and standalone phone processes."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".metadata.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        yield  # close releases the lock, including after a crash


def check_upload(fp):
    """Validate a still or open a GIF for clip sampling. MP4 and MOV are handled separately."""
    from PIL import Image, UnidentifiedImageError

    try:
        im = Image.open(fp, formats=[*FORMATS, "GIF"])
    except UnidentifiedImageError:
        raise Refused("not a picture: send a JPEG, PNG, WebP, GIF, MP4 or MOV file") from None
    except Image.DecompressionBombError:
        raise Refused(f"the picture has more than {MAX_PIXELS} pixels") from None
    if im.format != "GIF" and getattr(im, "n_frames", 1) > 1:
        raise Refused("animated pictures are not supported: send a still JPEG, PNG or WebP, a GIF, an MP4 or a MOV")
    w, h = im.size
    still = im.format != "GIF" or getattr(im, "n_frames", 1) == 1
    if still:
        if w < MIN_SIDE or h < MIN_SIDE:
            raise Refused(f"the picture is {w}x{h}; at least {MIN_SIDE}x{MIN_SIDE} pixels")
        if w * h > MAX_PIXELS:
            raise Refused(f"the picture is {w}x{h}; at most {MAX_PIXELS} pixels")
        if max(w, h) > MAX_SIDE:
            raise Refused(f"the picture is {w}x{h}; its longer side is at most {MAX_SIDE} pixels")
        im.load()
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

    def has_state(self) -> bool:
        return any((self.root / name).exists() for name in ("index.json", "picks.json"))

    def frame_count(self, pid: str) -> int:
        with self._lock:
            return self._frame_count(pid)

    def _frame_count(self, pid: str) -> int:
        meta = self._index().get(pid) if valid_id(pid) else None
        count = meta.get("frames", 1) if meta is not None else None
        if type(count) is not int or not 1 <= count <= clips.FPS * clips.MAX_SECONDS:
            raise Refused("picture metadata is missing or damaged; re-upload or select another picture")
        return count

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
            item = {
                "id": pid,
                "name": str(meta.get("name", "picture")),
                "width": int(meta.get("width", 0)),
                "height": int(meta.get("height", 0)),
                "added": float(meta.get("added", 0)),
                "frames": int(meta.get("frames", 1)),
            }
            out.append(item)
        out.sort(key=lambda p: (-p["added"], p["id"]))
        return out

    def add(self, data: bytes, filename: str | None = None) -> dict:
        """Check, normalise and store an uploaded picture. The same upload twice is stored once."""
        return self.add_file(io.BytesIO(data), len(data), filename)

    def add_file(self, fp, size: int, filename: str | None = None) -> dict:
        """`add` for a rewound binary file of `size` bytes, so a large clip never sits whole in memory."""
        from PIL import Image

        if not size:
            raise Refused("the upload is empty")
        head = fp.read(12)
        fp.seek(0)
        is_clip = head[4:8] == b"ftyp" or head[:4] == b"GIF8"
        if is_clip and size > MAX_CLIP_UPLOAD:
            raise Refused(f"the clip is larger than {MAX_CLIP_UPLOAD >> 20} MB")
        if not is_clip and size > MAX_UPLOAD:
            raise Refused(f"the picture is larger than {MAX_UPLOAD >> 20} MB")
        digest = hashlib.sha256()
        while chunk := fp.read(1 << 20):
            digest.update(chunk)
        fp.seek(0)
        pid = digest.hexdigest()[:16]
        frames: clips.Loop | tuple = ()
        try:
            if head[4:8] == b"ftyp":
                frames = clips.normalise(fp, None, _flatten, _jpeg)
                full = frames[0][0]
                stored = Image.open(io.BytesIO(full))
            else:
                im = check_upload(fp)
                if im.format == "GIF" and getattr(im, "n_frames", 1) > 1:
                    frames = clips.normalise(fp, im, _flatten, _jpeg)
                    full = frames[0][0]
                    stored = Image.open(io.BytesIO(full))
                else:
                    stored = _shrunk(_flatten(im), STORE_SIDE)
                    full = _jpeg(stored, 92)
            thumb = _jpeg(_shrunk(stored, THUMB_SIDE), 85)
        except Refused:
            raise
        except Exception as e:  # a decoder's own text can name this PC's temporary file
            print(f"screen library: {type(e).__name__}: {e}", file=sys.stderr)
            raise Refused("the picture or clip could not be read") from None
        with self._lock, _metadata_lock(self.root):
            index = self._index()
            if pid not in index and len(index) >= MAX_PICTURES:
                raise Refused(f"the library holds at most {MAX_PICTURES} pictures; remove one first")
            self.root.mkdir(parents=True, exist_ok=True)
            if len(frames) > 1:
                _write_atomic(self.root / f"{pid}.zip", clips.pack(frames))
            else:
                zip_path = self.root / f"{pid}.zip"
                try:
                    zip_path.unlink()
                except FileNotFoundError:
                    pass
            _write_atomic(self.root / f"{pid}.jpg", full)
            _write_atomic(self.root / f"{pid}.thumb.jpg", thumb)
            meta = index.get(pid) or {"name": _label(filename), "added": time.time()}
            meta.update(width=stored.width, height=stored.height, frames=len(frames) or 1)
            index[pid] = meta
            self._save_index(index)
        return {"id": pid, "name": meta["name"], "width": stored.width, "height": stored.height,
                "added": meta["added"], "frames": int(meta["frames"])}

    def remove(self, pid: str) -> None:
        if not valid_id(pid):
            raise ValueError("not a library picture id")
        with self._lock, _metadata_lock(self.root):
            index = self._index()
            if pid not in index:
                raise ValueError(f"no picture {pid} in the library")
            users = [s for s, p in self._picks().items() if p.get("image") == pid]
            if users:
                raise ValueError(f"screen {', '.join(users)} shows that picture; pick another for it first")
            del index[pid]
            self._save_index(index)
            for name in (f"{pid}.jpg", f"{pid}.thumb.jpg", f"{pid}.zip"):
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
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise Refused("picks.json is unreadable or damaged; back it up and repair it locally") from None
        if not isinstance(data, dict):
            raise Refused("picks.json is damaged; back it up and repair it locally")
        return data

    def intents(self, *, preview: bool) -> dict:
        """Serial -> (mode, legacy record). Invalid modes are not legacy picks."""
        with self._lock:
            records = self._picks()
        result = {}
        for serial, entry in records.items():
            if not isinstance(entry, dict):
                continue
            mode = entry.get("preview_mode", entry.get("mode")) if preview else entry.get("mode")
            legacy = mode is None and "mode" not in entry and not entry.get("preview_pick") and valid_id(entry.get("image"))
            if (mode == "photo" or legacy) and entry.get("placement") is not None:
                try:
                    Placement.parse(entry["placement"])
                except (TypeError, ValueError):
                    mode, legacy = "invalid", False
            if mode is None and ("mode" in entry or (preview and "preview_mode" in entry)):
                mode = "invalid"
            result[serial.upper()] = mode, entry if legacy else None
        return result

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
        self.update({}, pick=(serial.upper(), pid, placement))

    def update(self, modes: dict, *, preview: bool = False, pick=None, legacy=None) -> None:
        """Atomically update modes, one pick, or a batch of validated legacy modes."""
        key = "preview_mode" if preview else "mode"
        try:
            with self._lock, _metadata_lock(self.root):
                data = self._picks()
                before = dict(data)

                def record(serial):
                    previous = next((s for s in data if s.upper() == serial), serial)
                    old = data.pop(previous, None)
                    data[serial] = dict(old) if isinstance(old, dict) else {}
                    return data[serial]

                if pick is not None:
                    serial, pid, placement = pick
                    if pid is not None:
                        self.path(pid)
                        self._frame_count(pid)
                    entry = record(serial)
                    if pid is not None or not entry.get("image"):
                        if preview and "mode" not in entry and entry.get("image") != pid:
                            entry["preview_pick"] = True  # new dry/preview choices are not pre-upgrade live picks
                        entry.update(image=pid, placement=placement.as_dict())
                for serial, mode in modes.items():
                    record(serial)[key] = mode
                for serial, validated in (legacy or {}).items():
                    entry = next((value for s, value in data.items() if s.upper() == serial), None)
                    if entry == validated:
                        record(serial)[key] = "photo"
                if data != before:
                    _write_atomic(self.root / "picks.json", json.dumps(data, indent=1, sort_keys=True).encode())
        except FileNotFoundError:
            raise FileNotFoundError("picture is no longer in the library; re-upload or select another picture") from None
        except OSError:
            raise Refused("screen choice could not be saved; check the local screen library and retry") from None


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
