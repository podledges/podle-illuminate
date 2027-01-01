"""Draw the split light rails and fan hub at every Windows icon size."""

import math
from pathlib import Path

from PIL import Image, ImageDraw


def fan(size):
    scale = 8
    canvas = size * scale
    picture = Image.new('RGBA', (canvas, canvas))
    draw = ImageDraw.Draw(picture)
    ink, rim, cyan, pink, white = '#141416', '#3A3A3F', '#5CE1E6', '#FF9ED8', '#FFF1E6'

    def box(inset):
        i = round(inset * canvas)
        return i, i, canvas - 1 - i, canvas - 1 - i

    draw.rounded_rectangle(box(.012), round(.26 * canvas), ink, rim, max(1, round(.022 * canvas)))
    width = round(canvas * (.105 if size <= 24 else .08))
    for angle, color in ((-135, cyan), (45, pink)):
        draw.arc(box(.07), angle + 6, angle + 174, color, width)
    blades = 5 if size <= 24 else 7
    for i in range(blades):
        points = []
        for step in range(25):
            t = step / 24
            radius = canvas * (.087 + .214 * t)
            angle = (i + .44 * t * t) * math.tau / blades
            spread = .36 * math.sin(math.pi * t) ** .44 * math.tau / blades
            points.append([(canvas * .5 + radius * math.cos(a), canvas * .5 + radius * math.sin(a))
                           for a in (angle - spread, angle + spread)])
        draw.polygon([p[0] for p in points] + [p[1] for p in reversed(points)], white)
    draw.ellipse(box(.383), ink)
    draw.ellipse(box(.418), white)
    return picture.resize((size, size), Image.Resampling.LANCZOS)


if __name__ == '__main__':
    sizes = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
    fan(256).save(Path(__file__).with_name('illuminate.ico'), sizes=[(n, n) for n in sizes],
                  append_images=[fan(n) for n in sizes[:-1]])
