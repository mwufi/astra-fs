"""Paper-cut sky and tide, drawn as indexed scanlines at half resolution."""

import itertools
from math import cos, isqrt, pi, sin
from random import Random

W, H, FPS = 640, 360, 25
HORIZON = 230
BIT_COUNT = 16
BIT_X, BIT_Y, BIT_STEP = 200, 338, 16

# The sky and water share a slowly cycling palette. The sun is a separate ramp.
MORNING = ["162749", "206686", "72beb9", "a8e4ce", "ffaf77"]
EVENING = ["181836", "48468e", "9662a8", "c35c90", "ff9b78"]
SUN = ["fffae1", "ffed9e", "ffc059", "ff7d50"]
INKS = ["f7f5d9", "95c8d4", "ffe8bf", "725383", "394572", "223052", "111a36", "435883"]


def blend(a, b, weight):
    return tuple(round(x + (y - x) * weight) for x, y in zip(a, b))


def ramp(colors, size):
    colors = [bytes.fromhex(c) for c in colors]
    for i in range(size):
        at = i * (len(colors) - 1) / size
        yield blend(colors[int(at)], colors[int(at) + 1], at % 1)


def palette(colors):
    sky = list(ramp(colors, 112))
    water = [blend(c, (20, 25, 63), 0.35 + i / 120) for i, c in enumerate(sky[::-2])]
    sun = list(ramp(SUN, 64))
    return sky + water + sun + [bytes.fromhex(c) for c in INKS]


def planes(colors):
    # Limited-range BT.709. Each lookup table expands one palette index to a
    # byte in the respective full-resolution Y, Cb or Cr plane.
    tables = [bytearray(256) for _ in range(3)]
    for i, (r, g, b) in enumerate(colors):
        y = 0.2126 * r + 0.7152 * g + 0.0722 * b
        tables[0][i] = round(16 + 219 * y / 255)
        tables[1][i] = round(128 + 112 * (b - y) / (255 * (1 - 0.0722)))
        tables[2][i] = round(128 + 112 * (r - y) / (255 * (1 - 0.2126)))
    return tables


def ridge(points, ink):
    """One row span for each straight edge of a folded cliff."""
    for (x0, h0), (x1, h1) in itertools.pairwise(points):
        for h in range(max(h0, h1)):
            left, right = x0, x1
            if h >= min(h0, h1):
                cross = x0 + (x1 - x0) * (h - h0) // (h1 - h0)
                if h0 < h1:
                    left = cross
                else:
                    right = cross
            yield (HORIZON - h - 1) * W, left, right, ink


def landscapes():
    """Yield indexed frames before adding the proof lights or converting to YUV."""
    rng = Random(412)
    sky = [y * 112 // HORIZON for y in range(HORIZON)]
    water = [112 + y * 56 // (H - HORIZON) for y in range(H - HORIZON)]
    base = b"".join(bytes([color]) * W for color in sky + water)
    stars = [(rng.randrange(W), rng.randrange(138)) for _ in range(120)]
    waves = [
        (rng.randrange(W), rng.randrange(1, 99), rng.randrange(4, 36))
        for _ in range(220)
    ]
    cliffs = [
        list(ridge(points, ink))
        for ink, points in enumerate(
            [
                [
                    (-30, 48),
                    (88, 81),
                    (164, 44),
                    (208, 62),
                    (312, 0),
                    (412, 48),
                    (466, 36),
                    (538, 90),
                    (615, 40),
                    (670, 60),
                ],
                [
                    (-30, 70),
                    (56, 45),
                    (115, 64),
                    (255, 0),
                    (364, 0),
                    (510, 50),
                    (536, 46),
                    (618, 98),
                    (670, 58),
                ],
                [
                    (-30, 116),
                    (70, 43),
                    (100, 47),
                    (196, 0),
                    (439, 0),
                    (584, 62),
                    (670, 48),
                ],
                [(-30, 69), (114, 0), (515, 0), (670, 86)],
            ],
            235,
        )
    ]
    n = 0
    while True:
        t = n / FPS
        image = bytearray(base)
        for i, (x, y) in enumerate(stars):
            pos = y * W + (x + int(t * (1 + i % 4))) % W
            image[pos] = 232 if (n + i) % 97 < 20 else 233

        # A distant satellite follows a shallower orbit above the sun.
        cx = round(320 + 120 * sin(t * 0.315))
        cy = round(153 + 46 * sin(t * 0.53 + 0.7))
        for x, y, radius in [(round(320 + 212 * cos(t * 0.23)), 68, 14), (cx, cy, 86)]:
            for dy in range(-radius, min(radius, HORIZON - y)):
                if radius > 14 and dy > 10 and dy % 12 < dy // 16:
                    continue
                width = isqrt(radius * radius - dy * dy)
                ink = 234 if radius == 14 else 168 + (dy + radius) * 32 // radius
                pos = (y + dy) * W + x
                image[pos - width : pos + width] = bytes([ink]) * (2 * width)

        for i, spans in enumerate(cliffs):
            shift = round(5 * (i + 1) * sin(t * 0.315))
            for row, left, right, ink in spans:
                start, end = max(0, left + shift), min(W, right + shift)
                if end > start:
                    image[row + start : row + end] = bytes([ink]) * (end - start)

        for x, y, length in waves:
            pos = (HORIZON + y) * W + int(x + t * (6 + y / 7)) % (W - length)
            image[pos : pos + length] = bytes([water[y] + 3]) * length
        for y in range(0, 94, 2):
            offset = round((y + 8) * 0.26 * sin(y * 49 + t * 3))
            width = round((102 - y) * (0.52 + 0.24 * cos(y * 7 + t * 5)))
            pos = (HORIZON + y) * W + cx + offset
            image[pos - width : pos + width] = bytes([190 + y // 3]) * (2 * width)

        yield image
        n += 1


def frames():
    morning, evening = map(palette, (MORNING, EVENING))
    colors = [
        planes([blend(a, b, i / 128) for a, b in zip(morning, evening)])
        for i in range(129)
    ]
    for n, image in enumerate(landscapes()):
        t = n / FPS
        # The row of signal lights identifies the exact frame even when
        # adjacent images would otherwise pass the same color tolerances.
        for bit in range(BIT_COUNT):
            ink = 232 if n & (1 << bit) else 239
            pos = BIT_Y * W + BIT_X + bit * BIT_STEP
            for dy in range(-5, 5):
                start = pos + dy * W - 5
                image[start : start + 10] = bytes([ink]) * 10
        tables = colors[round(64 + 64 * sin(t * pi / 22.4))]
        yield b"".join(image.translate(table) for table in tables)
