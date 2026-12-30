#!/usr/bin/env python3
"""Render crisp anti-aliased Cue PNG icons directly from exact icon.svg vector math.

Matches cinebridge/static/icon.svg:
  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
    <rect width="64" height="64" rx="20" fill="#1d1d1f"/>
    <path d="M18 18v28M46 18v28" stroke="#ffffff" stroke-width="3" stroke-linecap="round"/>
    <path d="m28 22 14 10-14 10z" fill="#ffffff"/>
  </svg>

Uses 16x16 (256-sample) premultiplied-alpha supersampling on boundary pixels with
pure Python standard library (zero external dependencies).
"""
from __future__ import annotations

import math
from pathlib import Path
import struct
import sys
import zlib

BG_R, BG_G, BG_B = 0x1D, 0x1D, 0x1F  # #1d1d1f
FG_R, FG_G, FG_B = 0xFF, 0xFF, 0xFF  # #ffffff


def _dist_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx = bx - ax
    vy = by - ay
    wx = px - ax
    wy = py - ay
    denom = vx * vx + vy * vy
    if denom <= 0.0:
        return math.hypot(wx, wy)
    t = (wx * vx + wy * vy) / denom
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def _sdf_rect(x: float, y: float) -> float:
    # Rounded rect [0, 64] x [0, 64], rx=20 -> center (32, 32), inner half-size 12, radius 20
    qx = abs(x - 32.0) - 12.0
    qy = abs(y - 32.0) - 12.0
    ox = qx if qx > 0.0 else 0.0
    oy = qy if qy > 0.0 else 0.0
    inside = min(max(qx, qy), 0.0)
    return math.hypot(ox, oy) + inside - 20.0


def _sdf_fg(x: float, y: float) -> float:
    # Two vertical bars: (18,18)->(18,46) and (46,18)->(46,46), radius 1.5
    cy = 18.0 if y < 18.0 else (46.0 if y > 46.0 else y)
    dy = y - cy
    d_bar1 = math.hypot(x - 18.0, dy) - 1.5
    d_bar2 = math.hypot(x - 46.0, dy) - 1.5

    # Triangle A(28,22) -> B(42,32) -> C(28,42)
    d_ab = _dist_segment(x, y, 28.0, 22.0, 42.0, 32.0)
    d_bc = _dist_segment(x, y, 42.0, 32.0, 28.0, 42.0)
    d_ca = _dist_segment(x, y, 28.0, 42.0, 28.0, 22.0)
    d_tri_edge = min(d_ab, d_bc, d_ca)
    inside_tri = (
        x >= 28.0
        and (10.0 * (x - 28.0) - 14.0 * (y - 22.0) <= 0.0)
        and (10.0 * (x - 42.0) + 14.0 * (y - 32.0) <= 0.0)
    )
    d_tri = -d_tri_edge if inside_tri else d_tri_edge
    return min(d_bar1, d_bar2, d_tri)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def render_png(size: int) -> bytes:
    scale = 64.0 / float(size)
    margin = 0.75 * scale
    grid = 16
    inv_grid = 1.0 / grid
    samples = grid * grid
    offsets = [(i + 0.5) * inv_grid * scale for i in range(grid)]

    solid_transparent = b"\x00\x00\x00\x00"
    solid_bg = bytes((BG_R, BG_G, BG_B, 255))
    solid_fg = bytes((FG_R, FG_G, FG_B, 255))

    rows = []
    for py in range(size):
        y0 = py * scale
        cy = y0 + 0.5 * scale
        row = bytearray(1 + size * 4)  # filter byte 0 at row[0]
        pos = 1
        for px in range(size):
            x0 = px * scale
            cx = x0 + 0.5 * scale
            dr = _sdf_rect(cx, cy)
            if dr > margin:
                row[pos : pos + 4] = solid_transparent
                pos += 4
                continue
            df = _sdf_fg(cx, cy)
            if dr < -margin:
                if df > margin:
                    row[pos : pos + 4] = solid_bg
                    pos += 4
                    continue
                if df < -margin:
                    row[pos : pos + 4] = solid_fg
                    pos += 4
                    continue

            # 16x16 supersampling in premultiplied RGBA
            pr = pg = pb = pa = 0
            for oy in offsets:
                sy = y0 + oy
                # Symmetric around y=32, inline fast rect y-part
                qy = abs(sy - 32.0) - 12.0
                oy_r = qy if qy > 0.0 else 0.0
                cy_bar = 18.0 if sy < 18.0 else (46.0 if sy > 46.0 else sy)
                dy_bar2 = (sy - cy_bar) ** 2
                for ox in offsets:
                    sx = x0 + ox
                    qx = abs(sx - 32.0) - 12.0
                    ox_r = qx if qx > 0.0 else 0.0
                    inside_r = min(max(qx, qy), 0.0)
                    if math.hypot(ox_r, oy_r) + inside_r > 20.0:
                        continue
                    pa += 255
                    # Check fg
                    in_bar = ((sx - 18.0) ** 2 + dy_bar2 <= 2.25) or ((sx - 46.0) ** 2 + dy_bar2 <= 2.25)
                    in_tri = (
                        not in_bar
                        and sx >= 28.0
                        and (10.0 * (sx - 28.0) - 14.0 * (sy - 22.0) <= 0.0)
                        and (10.0 * (sx - 42.0) + 14.0 * (sy - 32.0) <= 0.0)
                    )
                    if in_bar or in_tri:
                        pr += FG_R
                        pg += FG_G
                        pb += FG_B
                    else:
                        pr += BG_R
                        pg += BG_G
                        pb += BG_B

            if pa == 0:
                row[pos : pos + 4] = solid_transparent
            else:
                # Un-premultiply cleanly: sum of RGB over covered subpixels * 255 / pa
                inv_cov = 255.0 / pa
                r = min(255, int(pr * inv_cov + 0.5))
                g = min(255, int(pg * inv_cov + 0.5))
                b = min(255, int(pb * inv_cov + 0.5))
                a = min(255, int(pa / samples + 0.5))
                row[pos] = r
                row[pos + 1] = g
                row[pos + 2] = b
                row[pos + 3] = a
            pos += 4
        rows.append(bytes(row))

    raw = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw, level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <pkg_root_dir>", file=sys.stderr)
        return 1
    pkg_root = Path(sys.argv[1]).resolve()
    ui_images = pkg_root / "app" / "ui" / "images"
    ui_images.mkdir(parents=True, exist_ok=True)

    cache: dict[int, bytes] = {}
    sizes = (16, 24, 48, 64, 72, 96, 128, 256, 512)
    for sz in sizes:
        data = render_png(sz)
        cache[sz] = data
        (ui_images / f"icon_{sz}.png").write_bytes(data)

    # Fallback literal placeholder file used by some fnOS built-in views
    (ui_images / "icon_{0}.png").write_bytes(cache[256])
    # fnpack standard root icons: ICON.PNG (64x64) and ICON_256.PNG (256x256)
    (pkg_root / "ICON.PNG").write_bytes(cache[64])
    (pkg_root / "ICON_256.PNG").write_bytes(cache[256])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
