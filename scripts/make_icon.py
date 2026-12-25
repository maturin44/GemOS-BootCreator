#!/usr/bin/env python3
"""Generate crisp application icons (.png and .ico) for GEM OS Boot Screen Creator."""

from __future__ import annotations

import argparse
from pathlib import Path
from PIL import Image, ImageDraw


def draw_icon(size: int = 256) -> Image.Image:
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    # Rounded dark-navy badge with cyan accent ring
    pad = int(size * 0.05)
    rad = int(size * 0.22)
    d.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=rad,
        fill=(15, 17, 26, 255),
        outline=(34, 211, 238, 255),
        width=max(2, size // 32),
    )

    # Stylized Game Bub landscape handheld body
    bx0, by0 = int(size * 0.14), int(size * 0.28)
    bx1, by1 = int(size * 0.86), int(size * 0.76)
    d.rounded_rectangle(
        [bx0, by0, bx1, by1],
        radius=int(size * 0.11),
        fill=(30, 34, 51, 255),
        outline=(90, 108, 155, 255),
        width=max(2, size // 64),
    )

    # 3:2 Screen bezel + glowing screen
    sx0, sy0 = int(size * 0.30), int(size * 0.35)
    sx1, sy1 = int(size * 0.70), int(size * 0.67)
    d.rounded_rectangle(
        [sx0 - 4, sy0 - 4, sx1 + 4, sy1 + 4],
        radius=int(size * 0.03),
        fill=(8, 10, 16, 255),
    )
    d.rectangle([sx0, sy0, sx1, sy1], fill=(16, 42, 66, 255))

    # Play triangle inside the 3:2 screen (boot animation icon)
    cx = (sx0 + sx1) // 2 + int(size * 0.015)
    cy = (sy0 + sy1) // 2
    tr = int(size * 0.095)
    d.polygon(
        [(cx - tr // 2, cy - tr), (cx - tr // 2, cy + tr), (cx + tr, cy)],
        fill=(34, 211, 238, 255),
    )

    # Left D-pad
    dx, dy = int(size * 0.215), int(size * 0.52)
    arm = int(size * 0.048)
    th = max(2, int(size * 0.02))
    d.rectangle([dx - arm, dy - th, dx + arm, dy + th], fill=(141, 150, 179, 255))
    d.rectangle([dx - th, dy - arm, dx + th, dy + arm], fill=(141, 150, 179, 255))

    # Right A/B buttons (emerald + cyan)
    r = max(3, int(size * 0.027))
    ax, ay = int(size * 0.805), int(size * 0.48)
    bx, by = int(size * 0.755), int(size * 0.56)
    d.ellipse([ax - r, ay - r, ax + r, ay + r], fill=(52, 211, 153, 255))
    d.ellipse([bx - r, by - r, bx + r, by + r], fill=(34, 211, 238, 255))

    # Top subtle cyan gem diamond emblem
    gx, gy = size // 2, int(size * 0.17)
    gr = int(size * 0.055)
    d.polygon(
        [(gx, gy - gr), (gx + gr, gy), (gx, gy + gr), (gx - gr, gy)],
        fill=(52, 211, 153, 255),
    )

    return im


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate PNG and/or ICO icons for GemOS-BootCreator")
    ap.add_argument("--png", type=Path, default=None, help="Output 256x256 PNG path")
    ap.add_argument("--ico", type=Path, default=None, help="Output multi-size Windows ICO path")
    args = ap.parse_args()

    im = draw_icon(256)
    if args.png:
        args.png.parent.mkdir(parents=True, exist_ok=True)
        im.save(args.png, format="PNG")
    if args.ico:
        args.ico.parent.mkdir(parents=True, exist_ok=True)
        im.save(args.ico, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
