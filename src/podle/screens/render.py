"""What the screens show, drawn on the host: a photo, an identify card and a live stats card.

Each `Card` owns one square canvas at its screen's size and one JPEG output buffer, both reused for every frame.
Pillow is optional (`pip install -e ".[screens]"`); without it the screen output reports itself
unavailable and nothing else changes. The palette is Sakura Frost (`CLAUDE.md`).
"""

from __future__ import annotations

import io
import math

from podle.screens.frame import MAX_JPEG, SIZE
from podle.screens.placement import DEFAULT, Placement, layout

BACKGROUND = (12, 10, 18)
WHITE = (255, 241, 230)  # warm white
PINK = (255, 158, 216)  # blush pink
CYAN = (92, 225, 230)  # ice cyan
DIM = (120, 110, 130)
QUALITIES = (90, 80, 70, 60)


def pillow_available() -> bool:
    try:
        import PIL.Image  # noqa: F401
    except ImportError:
        return False
    return True


def _font(size: int):
    from PIL import ImageFont

    return ImageFont.load_default(size=size)


class Card:
    """One screen's canvas and JPEG buffer. Not thread-safe: one per screen worker."""

    def __init__(self, size: int = SIZE, max_jpeg: int = MAX_JPEG) -> None:
        from PIL import Image, ImageDraw

        if size <= 0:
            raise ValueError(f"card size must be positive, got {size}")
        if max_jpeg <= 0:
            raise ValueError(f"card max_jpeg must be positive, got {max_jpeg}")
        self.size = size
        self.max_jpeg = max_jpeg
        self.image = Image.new("RGB", (size, size), BACKGROUND)
        self.draw = ImageDraw.Draw(self.image)
        self._jpeg = io.BytesIO()
        self._fonts = {s: _font(s) for s in (22, 30, 44, 88)}

    def _center(self, y: int, text: str, size: int, fill) -> None:
        self.draw.text((self.size // 2, y), text, font=self._fonts[size], fill=fill, anchor="mm")

    def _ring(self, color, width: int = 10) -> None:
        # The fan screens are round behind a square frame buffer: keep everything inside this circle.
        pad = width // 2 + 2
        self.draw.ellipse((pad, pad, self.size - pad, self.size - pad), outline=color, width=width)

    def identify(self, label: str, serial: str, index: int) -> bytes:
        """A card that says which screen this is: big number, the label, and its USB serial."""
        self.draw.rectangle((0, 0, self.size, self.size), fill=BACKGROUND)
        self._ring(PINK)
        self._center(150, str(index), 88, WHITE)
        self._center(235, label[:18], 30, PINK)
        self._center(285, serial[-8:], 22, CYAN)
        return self.jpeg()

    def photo(self, image, placement: Placement = DEFAULT) -> bytes:
        """`image` (a PIL image) placed on the panel by `placement`, never stretched.

        The default placement fills the screen: centre-cropped to a square and scaled to the panel.
        Whatever the picture does not cover is the card background. The site's preview is this JPEG.
        """
        from PIL import Image

        if placement.rotate:  # clockwise; Pillow's ROTATE_* names count counter-clockwise
            turn = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
            image = image.transpose(turn[placement.rotate])
        self.draw.rectangle((0, 0, self.size, self.size), fill=BACKGROUND)
        spot = layout(image.width, image.height, placement, self.size)
        if spot is not None:
            box, (left, top, right, bottom) = spot
            part = image.convert("RGB").resize((right - left, bottom - top), Image.Resampling.LANCZOS, box=box)
            self.image.paste(part, (left, top))
        return self.jpeg()

    def stats(self, readings: dict[str, float | None]) -> bytes:
        """CPU and GPU temperature and load; a missing or impossible reading shows as 'n/a'."""
        self.draw.rectangle((0, 0, self.size, self.size), fill=BACKGROUND)
        self._ring(CYAN, width=6)
        for y, who in ((128, "cpu"), (272, "gpu")):
            temp = _shown(readings.get(f"{who}_temp"), "°C", 0, 150)
            load = _shown(readings.get(f"{who}_load"), "%", 0, 100)
            self._center(y - 52, who.upper(), 22, DIM)
            self._center(y, temp, 44, WHITE if temp != "n/a" else DIM)
            self._center(y + 42, load, 30, PINK if load != "n/a" else DIM)
        return self.jpeg()

    def jpeg(self) -> bytes:
        """The canvas as a JPEG small enough for one screen frame."""
        for q in QUALITIES:
            self._jpeg.seek(0)
            self._jpeg.truncate()
            self.image.save(self._jpeg, "JPEG", quality=q)
            if self._jpeg.tell() <= self.max_jpeg:
                return self._jpeg.getvalue()
        raise ValueError("could not encode the card under the screen's size limit")


def _shown(value, unit: str, low: float, high: float) -> str:
    if value is None:
        return "n/a"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(v) or v < low or v > high:
        return "n/a"
    return f"{v:.0f}{unit}"


MAX_SOURCE_PIXELS = 64_000_000  # a 8000 x 8000 photo; refuse anything that would decode larger
MAX_SOURCE_BYTES = 64 << 20


def load_photo(path):
    """Open a local photo for a screen, read-only, with its EXIF rotation applied.

    Refuses files too large to be a photo before decoding them, and anything Pillow can't read.
    """
    from pathlib import Path

    from PIL import Image, ImageOps

    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"screen image not found: {p}")
    if p.stat().st_size > MAX_SOURCE_BYTES:
        raise ValueError(f"screen image {p} is larger than {MAX_SOURCE_BYTES >> 20} MB")
    with Image.open(p) as im:
        if im.width * im.height > MAX_SOURCE_PIXELS:
            raise ValueError(f"screen image {p} is {im.width}x{im.height}; at most {MAX_SOURCE_PIXELS} pixels")
        im.load()
        return ImageOps.exif_transpose(im).convert("RGB")
