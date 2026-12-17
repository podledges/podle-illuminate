"""Where a picture sits on a round 400x400 fan screen: move, zoom and quarter turns.

A `Placement` is relative to the default fit, which fills the screen edge to edge (the picture's
shorter side spans the panel, centred, never stretched):

* `x`, `y`: where the picture's centre sits, as a fraction of the screen's width from the centre
  (0, 0 is centred; 0.5 puts the centre on the right or bottom edge);
* `zoom`: a multiple of the default fit (1 fills the screen, 2 shows half as much, 0.5 leaves a border);
* `rotate`: a clockwise quarter turn count in degrees (0, 90, 180, 270), applied before the rest.

`layout` turns a placement into the source box to resample and the panel box to paste it in.
The site's preview and every frame sent to a screen are drawn through it (`podle.screens.render`),
so what the preview shows is what the screen gets. Pure math: no Pillow, no I/O.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

SIZE = 400  # the panel, in pixels (podle.screens.frame.SIZE)
MIN_ZOOM, MAX_ZOOM = 0.25, 4.0
MAX_SHIFT = 1.0  # the centre can move at most one screen width from the middle
ROTATIONS = (0, 90, 180, 270)


@dataclass(frozen=True)
class Placement:
    x: float = 0.0
    y: float = 0.0
    zoom: float = 1.0
    rotate: int = 0

    def __post_init__(self) -> None:
        for name in ("x", "y", "zoom"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"placement {name} must be a number")
        if not -MAX_SHIFT <= self.x <= MAX_SHIFT or not -MAX_SHIFT <= self.y <= MAX_SHIFT:
            raise ValueError(f"placement x and y must be between {-MAX_SHIFT:g} and {MAX_SHIFT:g}")
        if not MIN_ZOOM <= self.zoom <= MAX_ZOOM:
            raise ValueError(f"placement zoom must be between {MIN_ZOOM:g} and {MAX_ZOOM:g}")
        if isinstance(self.rotate, bool) or self.rotate not in ROTATIONS:
            raise ValueError("placement rotate must be 0, 90, 180 or 270")
        # Stored as plain floats and an int, so equal placements compare and serialise alike.
        object.__setattr__(self, "x", float(self.x))
        object.__setattr__(self, "y", float(self.y))
        object.__setattr__(self, "zoom", float(self.zoom))
        object.__setattr__(self, "rotate", int(self.rotate))

    @classmethod
    def parse(cls, data) -> "Placement":
        """A placement from a JSON object or a settings table; missing keys take the default fit."""
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("placement must be an object with x, y, zoom and rotate")
        unknown = set(data) - {"x", "y", "zoom", "rotate"}
        if unknown:
            raise ValueError(f"placement has unknown keys: {', '.join(sorted(unknown))}")
        return cls(**data)

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "zoom": self.zoom, "rotate": self.rotate}

    @property
    def is_default(self) -> bool:
        return self == DEFAULT


DEFAULT = Placement()


def rotated_size(width: int, height: int, rotate: int) -> tuple[int, int]:
    return (height, width) if rotate in (90, 270) else (width, height)


def layout(width: int, height: int, placement: Placement, size: int = SIZE):
    """Where a `width` x `height` picture (already turned by `placement.rotate`) lands on the panel.

    Returns `(source_box, panel_box)`: resample `source_box` (floats, inside the picture) to the
    size of `panel_box` (whole pixels, inside the panel) and paste it there; the rest of the panel is
    background. Returns None when no part of the picture is on the panel.
    """
    if width <= 0 or height <= 0:
        raise ValueError("a picture has a positive width and height")
    scale = size / min(width, height) * placement.zoom
    cx = size / 2 + placement.x * size
    cy = size / 2 + placement.y * size
    left, top = cx - width * scale / 2, cy - height * scale / 2
    right, bottom = left + width * scale, top + height * scale
    pl, pt = max(0, round(left)), max(0, round(top))
    pr, pb = min(size, round(right)), min(size, round(bottom))
    if pr <= pl or pb <= pt:
        return None
    source = (
        max(0.0, (pl - left) / scale),
        max(0.0, (pt - top) / scale),
        min(float(width), (pr - left) / scale),
        min(float(height), (pb - top) / scale),
    )
    return source, (pl, pt, pr, pb)
