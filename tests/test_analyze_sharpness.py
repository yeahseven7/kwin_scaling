# SPDX-FileCopyrightText: 2026 KDE Scaling contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/qtprobe/analyze-sharpness.py using synthetic images."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "qt_analyze_sharpness", ROOT / "tools/qtprobe/analyze-sharpness.py")
analyzer = importlib.util.module_from_spec(_spec)
sys.modules["qt_analyze_sharpness"] = analyzer
_spec.loader.exec_module(analyzer)

from PIL import Image  # noqa: E402


class SharpnessMetricTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)

    def save(self, name: str, image: Image.Image) -> pathlib.Path:
        p = self.dir / name
        image.save(p)
        return p

    def test_hard_vertical_edge(self):
        # 10x10: left half white, right half black -> one 255 step per row
        im = Image.new("L", (10, 10), 0)
        for y in range(10):
            for x in range(5):
                im.putpixel((x, y), 255)
        path = self.save("edge.png", im)
        arr = analyzer.luminance(path)
        r = analyzer.measure(arr, (0, 0, 10, 10))
        self.assertAlmostEqual(r["grad_x"], round(255 / 9, 2), places=2)
        self.assertEqual(r["grad_y"], 0.0)
        self.assertEqual(r["bright"], 50)
        self.assertEqual(r["mid_grey"], 0)

    def test_mid_grey_counts(self):
        im = Image.new("L", (10, 10), 100)
        path = self.save("mid.png", im)
        r = analyzer.measure(analyzer.luminance(path), (0, 0, 10, 10))
        self.assertEqual(r["bright"], 0)
        self.assertEqual(r["mid_grey"], 100)
        self.assertEqual(r["grad_x"], 0.0)
        self.assertEqual(r["grad_y"], 0.0)

    def test_crop_outside_image_rejected(self):
        im = Image.new("L", (10, 10), 0)
        path = self.save("small.png", im)
        with self.assertRaises(ValueError):
            analyzer.measure(analyzer.luminance(path), (0, 0, 20, 20))

    def test_missing_file_returns_error_code(self):
        self.assertEqual(analyzer.main([str(self.dir / "missing.png")]), 2)

    def test_json_output(self):
        im = Image.new("L", (10, 10), 100)
        path = self.save("json.png", im)
        import contextlib
        import io
        import json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = analyzer.main([str(path), "--crop", "0,0,10,10", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data[str(path)]["mid_grey"], 100)


if __name__ == "__main__":
    unittest.main()
