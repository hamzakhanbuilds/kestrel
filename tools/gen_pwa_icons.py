"""Draw the phone-app icons (pure Python, no imaging library): a white K on dark blue, teal accent.

    python tools/gen_pwa_icons.py            # rewrites bot/interfaces/static/*.png

``icon-maskable-512.png`` keeps the mark inside the middle 72 % so Android's adaptive-icon masks
never cut it.
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "bot" / "interfaces" / "static"
BG, WHITE, TEAL = (11, 18, 32), (244, 247, 251), (45, 212, 191)

# the K as strokes in a unit square: (x1, y1, x2, y2, colour)
STROKES = [
    (0.30, 0.22, 0.30, 0.78, WHITE),
    (0.34, 0.50, 0.70, 0.22, WHITE),
    (0.34, 0.50, 0.70, 0.78, TEAL),
]


def _distance(point: tuple[float, float], x1: float, y1: float, x2: float, y2: float) -> float:
    px, py = point
    dx, dy = x2 - x1, y2 - y1
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def render(size: int, scale: float) -> bytes:
    """RGB rows for a ``size`` square; ``scale`` is how much of it the mark may use (centred)."""
    half_width = 0.062 * scale
    rows = []
    offsets = [(0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)]  # 2x2 anti-aliasing
    for y in range(size):
        row = bytearray([0])  # PNG filter type 0
        for x in range(size):
            acc = [0.0, 0.0, 0.0]
            for ox, oy in offsets:
                ux = (x + ox) / size
                uy = (y + oy) / size
                gx, gy = (
                    (ux - 0.5) / scale + 0.5,
                    (uy - 0.5) / scale + 0.5,
                )  # into the mark's own square
                colour = BG
                for x1, y1, x2, y2, c in STROKES:
                    if _distance((gx, gy), x1, y1, x2, y2) <= half_width / scale:
                        colour = c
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

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # 8-bit RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(render(size, scale), 9))
        + chunk(b"IEND", b"")
    )


FILES = {
    "icon-192.png": (192, 1.0),
    "icon-512.png": (512, 1.0),
    "icon-maskable-512.png": (512, 0.72),
    "apple-touch-icon.png": (180, 1.0),
}

if __name__ == "__main__":
    for name, (size, scale) in FILES.items():
        (OUT / name).write_bytes(png(size, scale))
        print(f"wrote {OUT / name} ({size}x{size})")
