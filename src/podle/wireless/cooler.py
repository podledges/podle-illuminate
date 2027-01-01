"""The cooler screen a profile without an `[lcd]` table gets: live readings in the profile's colours.

The screen is the HydroShift II's built-in design, and it goes out through the pump's `AioComposer`
like any other display. It names no pump code, so the composer's default applies and a managed pump
stays managed.
"""

from __future__ import annotations

from dataclasses import replace

from .aio import DISPLAY_PRESET, AioSettings

READINGS = ("cpu_temp", "cpu_load", "gpu_temp", "gpu_load")
MIN_CONTRAST = 4.5  # against the screen's black background, as WCAG asks of normal text

RGB = tuple[int, int, int]


def contrast_on_black(rgb) -> float:
    """WCAG contrast ratio of this colour on black: 1 (black) to 21 (white)."""
    r, g, b = (c / 255 / 12.92 if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb)
    return (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05) / 0.05


def readable(rgb) -> RGB:
    """`rgb`, or if it is too dark to read on black, its hue at full brightness plus just enough white."""
    color = tuple(int(c) for c in rgb)
    if contrast_on_black(color) >= MIN_CONTRAST:
        return color
    top = max(color)
    full = [c * 255 / top for c in color] if top else [255.0] * 3
    for white in range(0, 101, 5):
        color = tuple(round(c + (255 - c) * white / 100) for c in full)
        if contrast_on_black(color) >= MIN_CONTRAST:
            break
    return color


def text_colors(palette) -> tuple[RGB, RGB, RGB]:
    """(label, value, unit) from a palette's colours, in its own order.

    The number is the brightest colour. The label and the unit take the next ones, those that read
    well as they are before those that have to be lightened.
    """
    colors = list(palette)
    if not colors:
        return ((255, 255, 255),) * 3
    value = max(range(len(colors)), key=lambda i: contrast_on_black(colors[i]))
    rest = [c for i, c in enumerate(colors) if i != value]
    rest.sort(key=lambda c: contrast_on_black(c) < MIN_CONTRAST)
    label = rest[0] if rest else colors[value]
    unit = rest[1] if len(rest) > 1 else label
    return readable(label), readable(colors[value]), readable(unit)


def default_display(palette: dict) -> AioSettings:
    """The default screen in this palette's colours (`params["palette"]`: name -> RGB)."""
    label, value, unit = text_colors(palette.values())
    return replace(DISPLAY_PRESET, label_rgb=label, value_rgb=value, unit_rgb=unit)


def with_readings(display: AioSettings, readings: dict) -> tuple[AioSettings, dict[str, float]]:
    """`display` showing only the pages that have a reading, and those values. A missing one never shows 0."""
    have = {k: readings[k] for k in READINGS if readings.get(k) is not None}
    return replace(display, **{f"show_{k}": k in have for k in READINGS}), have
