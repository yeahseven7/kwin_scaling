#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 KDE Scaling contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reproduce the sharpness metrics from docs/ROOT_CAUSE_REPORT.md.

Each image is converted to 8-bit luminance (Pillow "L"), cropped to the text
region, and summarised with the same four statistics as the report:

  grad_x     mean |I[x+1,y] - I[x,y]|   (horizontal edge strength)
  grad_y     mean |I[x,y+1] - I[x,y]|   (vertical edge strength)
  bright     number of pixels with luminance >= 200
  mid_grey   number of pixels with luminance in [30, 199]

Higher gradients and fewer mid-grey pixels indicate steeper, crisper text
edges. The crop defaults to the (10, 10)-(360, 100) text region of the
qtprobe screenshots used in the report; pass --crop X0,Y0,X1,Y1 to compare
another region. The pixel counts are only comparable between images whose
crop has the same size.

Requires Pillow (python3 -c "import PIL") and numpy.

Usage:
  analyze-sharpness.py IMAGE [IMAGE ...] [--crop X0,Y0,X1,Y1] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_CROP = (10, 10, 360, 100)
BRIGHT_THRESHOLD = 200
MID_LOW = 30


def luminance(path: Path):
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - environment dependent
        sys.exit("Pillow is required (python3 -m pip install Pillow)")
    import numpy as np
    try:
        with Image.open(path) as im:
            return np.asarray(im.convert("L"), dtype=np.float64)
    except (OSError, ValueError, SyntaxError) as exc:
        raise ValueError(f"{path}: cannot read image: {exc}") from exc


def measure(arr, crop: tuple[int, int, int, int]) -> dict:
    import numpy as np
    if arr.ndim != 2:
        raise ValueError("expected a single-channel image")
    height, width = arr.shape
    x0, y0, x1, y1 = crop
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ValueError(f"crop {crop} is outside the image ({width}x{height})")
    region = arr[y0:y1, x0:x1]
    if region.shape[0] < 2 or region.shape[1] < 2:
        raise ValueError("crop must be at least 2x2 pixels")
    grad_x = float(np.abs(np.diff(region, axis=1)).mean())
    grad_y = float(np.abs(np.diff(region, axis=0)).mean())
    bright = int((region >= BRIGHT_THRESHOLD).sum())
    mid = int(((region >= MID_LOW) & (region < BRIGHT_THRESHOLD)).sum())
    return {
        "width": int(region.shape[1]),
        "height": int(region.shape[0]),
        "grad_x": round(grad_x, 2),
        "grad_y": round(grad_y, 2),
        "bright": bright,
        "mid_grey": mid,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("images", nargs="+", type=Path)
    ap.add_argument("--crop", default="10,10,360,100",
                    help="crop rectangle X0,Y0,X1,Y1 (default: %(default)s)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args(argv)

    try:
        parts = [int(v) for v in args.crop.split(",")]
    except ValueError:
        sys.exit("--crop must be X0,Y0,X1,Y1 integers")
    if len(parts) != 4:
        sys.exit("--crop must be X0,Y0,X1,Y1 integers")
    crop = tuple(parts)

    results = {}
    for path in args.images:
        try:
            arr = luminance(path)
            results[str(path)] = measure(arr, crop)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps(results, indent=2))
        return 0

    name_width = max(4, max(len(k) for k in results))
    print(f"{'image':<{name_width}}  {'size':>9}  {'grad_x':>6}  {'grad_y':>6}  {'bright':>6}  {'mid_grey':>8}")
    for name, r in results.items():
        print(f"{name:<{name_width}}  {r['width']:>4}x{r['height']:<4}  "
              f"{r['grad_x']:>6.2f}  {r['grad_y']:>6.2f}  {r['bright']:>6}  {r['mid_grey']:>8}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
