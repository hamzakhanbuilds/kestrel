"""Draw the phone-app icons (pure Python): the Kestrel wing mark on ink, with an ember eye.

    python tools/gen_pwa_icons.py            # rewrites bot/interfaces/static/*.png

``icon-maskable-512.png`` keeps the mark inside the middle 72 % so Android's adaptive-icon masks
never cut it. The mark is the one in ``static/logo.svg``: two wing curves, a body line and an eye,
drawn here as thick polylines.
"""

from __future__ import annotations

import itertools
import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "bot" / "interfaces" / "static"
BG, CREAM, EMBER = (16, 32, 43), (244, 237, 227), (219, 132, 72)
HALF_WIDTH = 4.5 / 100  # stroke width 9 in the 100-unit mark
EYE, EYE_RADIUS = (0.50, 0.30), 0.065


def _curve(
    p0: tuple[float, float], p1: tuple[float, float], p2: tuple[float, float], steps: int = 18
) -> list[tuple[float, float]]:
    points = []
    for i in range(steps + 1):
        t = i / steps
        points.append(
            (
                (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t**2 * p2[0],
                (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t**2 * p2[1],
            )
        )
    return points


def _segments() -> list[tuple[float, float, float, float]]:
    wing = (
        _curve((0.12, 0.40), (0.34, 0.22), (0.50, 0.46))
        + _curve((0.50, 0.46), (0.66, 0.22), (0.88, 0.40))[1:]
    )
    lines = [*itertools.pairwise(wing), ((0.50, 0.46), (0.50, 0.78))]
    return [(a[0], a[1], b[0], b[1]) for a, b in lines]


SEGMENTS = _segments()


def _distance(point: tuple[float, float], segment: tuple[float, float, float, float]) -> float:
    px, py = point
    x1, y1, x2, y2 = segment
    dx, dy = x2 - x1, y2 - y1
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _colour_at(gx: float, gy: float) -> tuple[int, int, int]:
    if math.hypot(gx - EYE[0], gy - EYE[1]) <= EYE_RADIUS:
        return EMBER
    if 0.0 <= gx <= 1.0 and 0.1 <= gy <= 0.9:  # quick reject far from the mark
        for segment in SEGMENTS:
            x1, y1, x2, y2 = segment
            near_x = min(x1, x2) - HALF_WIDTH <= gx <= max(x1, x2) + HALF_WIDTH
            near_y = min(y1, y2) - HALF_WIDTH <= gy <= max(y1, y2) + HALF_WIDTH
            if near_x and near_y and _distance((gx, gy), segment) <= HALF_WIDTH:
                return CREAM
    return BG


def render(size: int, scale: float) -> bytes:
    """RGB rows for a ``size`` square; ``scale`` is how much of it the mark may use (centred)."""
    rows = []
    offsets = [(0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)]  # 2x2 anti-aliasing
    for y in range(size):
        row = bytearray([0])  # PNG filter type 0
        for x in range(size):
            acc = [0.0, 0.0, 0.0]
            for ox, oy in offsets:
                gx = ((x + ox) / size - 0.5) / scale + 0.5
                gy = ((y + oy) / size - 0.5) / scale + 0.5
                colour = _colour_at(gx, gy)
                for i in range(3):
                    acc[i] += colour[i]
            row.extend(int(a / len(offsets)) for a in acc)
        rows.append(bytes(row))
    return b"".join(rows)


def png(size: int, scale: float) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return (
            struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(render(size, scale), 9))
        + chunk(b"IEND", b"")
    )


def main() -> None:
    for name, size, scale in (
        ("icon-192.png", 192, 0.84),
        ("icon-512.png", 512, 0.84),
        ("icon-maskable-512.png", 512, 0.62),  # inside the 72 % safe zone
        ("apple-touch-icon.png", 180, 0.84),
    ):
        (OUT / name).write_bytes(png(size, scale))
        print("wrote", OUT / name)


if __name__ == "__main__":
    main()
