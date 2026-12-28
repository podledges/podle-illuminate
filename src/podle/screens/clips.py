"""Short fan-screen loops. Decode once on upload; only placed JPEGs reach the USB worker.

The TL LCD protocol is one 400x400 JPEG per `PushJpg` transfer (`docs/screens.md`).
There is no on-device animation command on that USB path, so a GIF or MP4 is sampled here into
a bounded JPEG loop and streamed at `FPS`. Audio, metadata, and unsampled source frames are dropped.
"""

from __future__ import annotations

import io
import math
import re
from zipfile import ZIP_STORED, ZipFile

from podle.screens import Refused

FPS = 8
MAX_SECONDS = 10
MAX_PIXELS = 4096 * 2160
MAX_INPUT_FRAMES = 600
MAX_BYTES = 32 << 20
MAX_RENDERED_BYTES = 32 << 20  # total bytes across all placed frames of one rendered loop
MAX_EDGE = 1280
_NAME = re.compile(r"^[0-9]+-[1-9][0-9]*\.jpg\Z")

# A frame and the number of 1/FPS ticks to hold it. Long pauses need just one JPEG.
Loop = tuple[tuple[bytes, int], ...]


def _size(width, height):
    if min(width, height) < 64 or max(width, height) > 4096 or width * height > MAX_PIXELS:
        raise Refused("clips need at least 64x64 pixels and at most 4096 per side")


def _gif_timeline(image):
    from PIL import ImageSequence

    _size(*image.size)
    elapsed = 0.0
    for frame in ImageSequence.Iterator(image):
        _size(*frame.size)
        elapsed += (frame.info.get("duration") or 100) / 1000
        yield elapsed, frame


def _mp4_timeline(fp):
    try:
        import av
    except ImportError:
        raise Refused('MP4 needs PyAV: pip install -e ".[screens]"') from None

    # Bytes in, no probing, no playlists, no data references, no URL inputs.
    with av.open(
        fp,
        format="mp4",
        options={"enable_drefs": "0", "max_pixels": str(MAX_PIXELS)},
    ) as video:
        if not video.streams.video:
            raise Refused("the MP4 has no video track")
        stream = video.streams.video[0]
        codec = getattr(stream, "codec_context", None) or stream
        _size(codec.width, codec.height)
        codec.thread_count = 1
        first = None
        fallback = 1 / float(stream.average_rate or 30)
        for frame in video.decode(stream):
            _size(frame.width, frame.height)
            if frame.pts is None:
                raise Refused("the MP4 is missing timestamps")
            if first is None:
                first = frame.pts
            duration = float(frame.duration * frame.time_base) if frame.duration else fallback
            yield float((frame.pts - first) * frame.time_base + duration), frame


def _as_image(frame, flatten, is_gif: bool):
    from PIL import Image

    if is_gif:
        image = flatten(frame)
    else:
        image = frame.to_image()
        if frame.rotation:
            image = image.rotate(frame.rotation, expand=True)
    if image.mode != "RGB":
        image = image.convert("RGB")
    image.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
    return image


def normalise(fp, gif, flatten, jpeg) -> Loop:
    """Sample the clip in `fp` on its source timeline, discarding audio, metadata and unsampled frames."""
    frames = []
    ticks = total = 0
    is_gif = gif is not None
    for count, (end, frame) in enumerate(_gif_timeline(gif) if is_gif else _mp4_timeline(fp), 1):
        if not math.isfinite(end) or end < 0:
            raise Refused("the clip has unusable timestamps")
        if count > MAX_INPUT_FRAMES:
            break
        until = min(MAX_SECONDS * FPS, math.ceil(end * FPS - 1e-6))
        if until <= ticks:
            continue
        encoded = jpeg(_as_image(frame, flatten, is_gif), 90)
        if total + len(encoded) > MAX_BYTES:
            if not frames:
                raise Refused("the first frame is too large after decoding")
            break
        total += len(encoded)
        frames.append((encoded, until - ticks))
        ticks = until
        if ticks >= MAX_SECONDS * FPS:
            break
    if not frames:
        raise Refused("no readable frames in this clip")
    return tuple(frames)


def pack(frames: Loop) -> bytes:
    out = io.BytesIO()
    with ZipFile(out, "w", compression=ZIP_STORED) as archive:
        for index, (jpeg, ticks) in enumerate(frames):
            archive.writestr(f"{index}-{ticks}.jpg", jpeg)
    return out.getvalue()


def render(path, card, placement, alive=None, *, max_bytes: int = MAX_RENDERED_BYTES) -> Loop:
    """Place the entire loop, never extracting files to disk.

    `alive` is polled between frames: once it is false the render stops and returns an empty loop.
    """
    from PIL import Image

    frames = []
    rendered_bytes = 0
    with ZipFile(path) as archive:
        files = archive.infolist()
        if any(not _NAME.match(f.filename) or f.file_size > MAX_BYTES for f in files):
            raise ValueError("the stored clip is damaged")
        files.sort(key=lambda f: int(f.filename.split("-")[0]))
        if [int(f.filename.split("-")[0]) for f in files] != list(range(len(files))):
            raise ValueError("the stored clip is damaged")
        if len(files) > MAX_SECONDS * FPS or sum(f.file_size for f in files) > MAX_BYTES:
            raise ValueError("oversized stored clip")
        for entry in files:
            if alive is not None and not alive():
                return ()
            ticks = int(entry.filename.split("-")[1].removesuffix(".jpg"))
            with Image.open(io.BytesIO(archive.read(entry)), formats=["JPEG"]) as image:
                _size(*image.size)
                frame = card.photo(image, placement)
                rendered_bytes += len(frame)
                if rendered_bytes > max_bytes:
                    raise ValueError("oversized rendered clip")
                frames.append((frame, max(1, ticks)))
    if not frames:
        raise ValueError("the stored clip is empty")
    return tuple(frames)
