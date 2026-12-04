"""Generate crisp geometric FluxGet PNG icons using Python standard library only."""

from __future__ import annotations

import math
import os
import struct
import zlib
from pathlib import Path
from typing import Iterable, List, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent

TARGETS: List[Tuple[Path, int]] = [
    (ROOT_DIR / "extension" / "icons" / "icon16.png", 16),
    (ROOT_DIR / "extension" / "icons" / "icon32.png", 32),
    (ROOT_DIR / "extension" / "icons" / "icon48.png", 48),
    (ROOT_DIR / "extension" / "icons" / "icon128.png", 128),
    (ROOT_DIR / "ui" / "icon.png", 128),
    (ROOT_DIR / "assets" / "fluxget.png", 256),
]
ICO_PATH = ROOT_DIR / "assets" / "fluxget.ico"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    chunk = chunk_type + data
    crc = zlib.crc32(chunk) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", crc)


def encode_rgba_png(width: int, height: int, pixels: bytearray) -> bytes:
    """Encode a flat RGBA bytearray into a valid PNG byte stream."""
    raw_rows = bytearray()
    stride = width * 4
    for y in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        start = y * stride
        raw_rows.extend(pixels[start : start + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _lerp_rgb(c1: Tuple[float, float, float], c2: Tuple[float, float, float], t: float) -> Tuple[float, float, float]:
    t = _clamp(t)
    return (_lerp(c1[0], c2[0], t), _lerp(c1[1], c2[1], t), _lerp(c1[2], c2[2], t))


def _rounded_rect_sdf(px: float, py: float, cx: float, cy: float, half_w: float, half_h: float, radius: float) -> float:
    dx = abs(px - cx) - (half_w - radius)
    dy = abs(py - cy) - (half_h - radius)
    ox = max(dx, 0.0)
    oy = max(dy, 0.0)
    return math.hypot(ox, oy) + min(max(dx, dy), 0.0) - radius


def _point_in_polygon(px: float, py: float, poly: Iterable[Tuple[float, float]]) -> bool:
    pts = list(poly)
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _dist_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx = bx - ax
    vy = by - ay
    wx = px - ax
    wy = py - ay
    len_sq = vx * vx + vy * vy
    if len_sq <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = _clamp((wx * vx + wy * vy) / len_sq)
    proj_x = ax + t * vx
    proj_y = ay + t * vy
    return math.hypot(px - proj_x, py - proj_y)


# Spec §3.1 FluxGet Glyph on a 24x24 grid:
# - Solid #C2410C rounded square field (no gradient, no baked shadow)
# - Pure white downward arrow: 4 staggered 2px shaft bars + centered 12x8 triangle head
# Normalized cleanly inside [0, 1] x [0, 1]
BARS_NORM: List[Tuple[float, float, float, float]] = [
    (7.0 / 24.0, 4.2 / 24.0, 9.0 / 24.0, 14.8 / 24.0),   # height ratio 14
    (10.0 / 24.0, 7.2 / 24.0, 12.0 / 24.0, 14.8 / 24.0), # height ratio 10
    (13.0 / 24.0, 2.7 / 24.0, 15.0 / 24.0, 14.8 / 24.0), # height ratio 16
    (16.0 / 24.0, 5.7 / 24.0, 18.0 / 24.0, 14.8 / 24.0), # height ratio 12
]
ARROW_HEAD_POLY: List[Tuple[float, float]] = [
    (6.0 / 24.0, 14.6 / 24.0),
    (19.0 / 24.0, 14.6 / 24.0),
    (12.5 / 24.0, 21.6 / 24.0),
]


def _sample_pixel(nx: float, ny: float, size: int) -> Tuple[float, float, float, float]:
    """Evaluate premultiplied-friendly RGBA [0..1] at normalized coordinate (nx, ny)."""
    margin = 0.04
    half = 0.5 - margin
    radius = 0.21
    sdf = _rounded_rect_sdf(nx, ny, 0.5, 0.5, half, half, radius)

    aa = 1.25 / max(size * 2, 16)
    badge_alpha = _clamp(0.5 - sdf / aa)
    if badge_alpha <= 0.0:
        return (0.0, 0.0, 0.0, 0.0)

    # Solid Spec §3.1 burnt orange #C2410C (no gradient, no baked shadow)
    r = 194.0 / 255.0
    g = 65.0 / 255.0
    b = 12.0 / 255.0

    in_bar = any(x0 <= nx <= x1 and y0 <= ny <= y1 for (x0, y0, x1, y1) in BARS_NORM)
    in_head = _point_in_polygon(nx, ny, ARROW_HEAD_POLY)
    if in_bar or in_head:
        r, g, b = 1.0, 1.0, 1.0

    return (r, g, b, badge_alpha)


def render_icon(size: int) -> bytes:
    """Render a square FluxGet PNG icon of dimension size x size using 4x4 SSAA."""
    ss = 4
    pixels = bytearray(size * size * 4)
    inv_ss = 1.0 / ss
    inv_total = 1.0 / (ss * ss)

    for y in range(size):
        for x in range(size):
            acc_r = 0.0
            acc_g = 0.0
            acc_b = 0.0
            acc_a = 0.0
            for sy in range(ss):
                ny = (y + (sy + 0.5) * inv_ss) / size
                for sx in range(ss):
                    nx = (x + (sx + 0.5) * inv_ss) / size
                    sr, sg, sb, sa = _sample_pixel(nx, ny, size)
                    acc_r += sr * sa
                    acc_g += sg * sa
                    acc_b += sb * sa
                    acc_a += sa

            alpha = acc_a * inv_total
            if alpha > 1e-6:
                out_r = _clamp((acc_r * inv_total) / alpha)
                out_g = _clamp((acc_g * inv_total) / alpha)
                out_b = _clamp((acc_b * inv_total) / alpha)
            else:
                out_r = out_g = out_b = 0.0

            idx = (y * size + x) * 4
            pixels[idx] = int(round(out_r * 255.0))
            pixels[idx + 1] = int(round(out_g * 255.0))
            pixels[idx + 2] = int(round(out_b * 255.0))
            pixels[idx + 3] = int(round(_clamp(alpha) * 255.0))

    return encode_rgba_png(size, size, pixels)


def build_ico(sizes: List[int]) -> bytes:
    """Build a multi-resolution Windows .ico file containing PNG-encoded frames."""
    frames = [(s, render_icon(s)) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = bytearray()
    payloads = bytearray()
    for sz, png in frames:
        w = 0 if sz >= 256 else sz
        h = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(png), offset))
        payloads.extend(png)
        offset += len(png)
    return header + bytes(entries) + bytes(payloads)


def main() -> None:
    for path, size in TARGETS:
        os.makedirs(path.parent, exist_ok=True)
        png_bytes = render_icon(size)
        path.write_bytes(png_bytes)
        print(f"Generated {path.relative_to(ROOT_DIR)} ({size}x{size}, {len(png_bytes)} bytes)")

    ICO_PATH.parent.mkdir(parents=True, exist_ok=True)
    ico_sizes = [16, 24, 32, 48, 64, 128, 256]
    ico_bytes = build_ico(ico_sizes)
    ICO_PATH.write_bytes(ico_bytes)
    print(f"Generated {ICO_PATH.relative_to(ROOT_DIR)} ({ico_sizes}, {len(ico_bytes)} bytes)")


if __name__ == "__main__":
    main()
