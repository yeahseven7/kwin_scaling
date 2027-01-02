# SPDX-FileCopyrightText: 2026 KDE Scaling contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/qtprobe/run-before-after.py using mocks and synthetic fixtures.

No test touches the host's Qt installation or display configuration: the probe
process, screenshot capture, kscreen-doctor and the patcher gate are all
replaced by fakes, and screenshots/logs are generated in temporary files.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "qt_run_before_after", ROOT / "tools/qtprobe/run-before-after.py")
harness = importlib.util.module_from_spec(_spec)
sys.modules["qt_run_before_after"] = harness
_spec.loader.exec_module(harness)

from PIL import Image, ImageDraw  # noqa: E402


def trace_text(*, pref_raw=90, dest=(640, 480), buffer=(480, 360)):
    lines = []
    if pref_raw is not None:
        lines.append(f"[10] wp_fractional_scale_v1#20.preferred_scale({pref_raw})")
    if dest is not None:
        lines.append(f"[11] wp_viewport#21.set_destination({dest[0]}, {dest[1]})")
    if buffer is not None:
        lines.append(
            f"[12] wl_shm_pool#22.create_buffer(new id wl_buffer#23, 0, "
            f"{buffer[0]}, {buffer[1]}, {buffer[0] * 4}, 1)")
    return "\n".join(lines) + ("\n" if lines else "")


def make_report(**overrides):
    report = {
        "qt_version": "6.12.1",
        "platform": "wayland",
        "screen": "eDP-1",
        "window_logical": "640x480",
        "window_dpr": 0.75,
        "grab": "480x360",
    }
    report.update(overrides)
    return report


def log_text(trace, reports):
    lines = []
    if trace:
        lines.append(trace.rstrip("\n"))
    for report in reports:
        lines.append("QTPROBE_JSON " + json.dumps(report))
    return "\n".join(lines) + "\n"


def consistent_case(scale, mode, dest=(640, 480), **report_overrides):
    eff = harness.expected_buffer_scale(mode, scale)
    bw, bh = round(dest[0] * eff), round(dest[1] * eff)
    trace = trace_text(pref_raw=round(scale * 120), dest=dest, buffer=(bw, bh))
    report = make_report(window_logical=f"{dest[0]}x{dest[1]}", window_dpr=eff,
                         grab=f"{bw}x{bh}")
    report.update(report_overrides)
    return log_text(trace, [report])


def make_screenshot(path, *, window_rect=(50, 60, 480, 360), extra_rects=(),
                    draw_window=True, size=(1000, 800)):
    img = Image.new("RGB", size, (90, 100, 110))
    draw = ImageDraw.Draw(img)
    if draw_window:
        x, y, w, h = window_rect
        draw.rectangle([x, y, x + w - 1, y + h - 1], fill=harness.PROBE_BG)
        if w >= 240 and h >= 120:
            for i in range(0, 48, 4):
                draw.line([x + 20, y + 30 + i, x + min(w - 10, 200), y + 30 + i],
                          fill=(255, 255, 255))
            draw.line([x + 20, y + 150, x + min(w - 10, 220), y + 150], fill=(255, 255, 255))
    for rx, ry, rw, rh in extra_rects:
        draw.rectangle([rx, ry, rx + rw - 1, ry + rh - 1], fill=harness.PROBE_BG)
    img.save(path)


class FakeProc:
    def __init__(self, returncode=0, timeout=False):
        self.returncode = returncode
        self._timeout = timeout
        self._killed = False

    def poll(self):
        if self._timeout and not self._killed:
            return None
        return self.returncode

    def wait(self, timeout=None):
        if self._timeout and not self._killed:
            raise subprocess.TimeoutExpired(cmd="qtprobe", timeout=timeout)
        return self.returncode

    def kill(self):
        self._killed = True
        self.returncode = -9


class FakeTime:
    def sleep(self, seconds):
        pass


class RunCaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = pathlib.Path(self.tmp.name)
        self.fake_time = FakeTime()
        patcher = mock.patch.object(harness, "time", self.fake_time)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_case(self, *, scale=0.75, mode="patched", log=None, screenshot=None,
                 capture_error=None, start_error=None, returncode=0, timeout=False,
                 window_rect=None, extra_rects=(), draw_window=True):
        if log is None:
            log = consistent_case(scale, mode)
        probe = self.work / "qtprobe"
        probe.write_text("")
        dest_dir = self.work / "patched"
        dest_dir.mkdir(exist_ok=True)

        def fake_start_probe(probe_arg, prefix, seconds, log_path, dest, mode_arg):
            if start_error is not None:
                raise start_error
            log_path.write_text(log)
            return FakeProc(returncode=returncode, timeout=timeout)

        def fake_capture(shot):
            if capture_error is not None:
                raise capture_error
            if screenshot is False:
                return
            if screenshot is not None:
                shot.write_bytes(screenshot)
                return
            if window_rect is None:
                rect = (50, 60, round(harness.PROBE_LOGICAL[0] * scale),
                        round(harness.PROBE_LOGICAL[1] * scale))
            else:
                rect = window_rect
            make_screenshot(shot, window_rect=rect, extra_rects=extra_rects,
                            draw_window=draw_window)

        with mock.patch.object(harness, "start_probe", new=fake_start_probe), \
             mock.patch.object(harness, "capture_screenshot", new=fake_capture):
            return harness.run_case(probe, self.work, "0", mode, scale, dest_dir, 0.05, 1)

    def assert_error_contains(self, row, fragment):
        self.assertFalse(row["ok"])
        joined = "\n".join(row["errors"])
        self.assertIn(fragment, joined, msg=f"errors were: {row['errors']}")

    # -- passing cases -----------------------------------------------------

    def test_valid_cases_pass_for_all_scales_and_modes(self):
        for scale in (0.75, 0.8, 0.9, 1.0, 1.25):
            for mode in ("unpatched", "patched"):
                with self.subTest(scale=scale, mode=mode):
                    row = self.run_case(scale=scale, mode=mode)
                    self.assertTrue(row["ok"], row["errors"])
                    self.assertEqual(row["errors"], [])
                    self.assertEqual(row["warnings"], [])
                    self.assertIsNotNone(row["metrics"])
                    self.assertIsNotNone(row["probe"])
                    self.assertEqual(row["preferred_scale"], round(scale, 4))

    def test_unpatched_clamped_buffer_is_expected_at_sub_100_percent(self):
        row = self.run_case(scale=0.75, mode="unpatched")
        self.assertTrue(row["ok"], row["errors"])
        self.assertEqual(row["buffer"], "640x480")
        self.assertEqual(row["probe"]["window_dpr"], 1.0)

    def test_rounding_tolerance_accepts_ceil_rounded_buffer(self):
        log = consistent_case(0.75, "patched", dest=(640, 481))
        row = self.run_case(scale=0.75, mode="patched", log=log, window_rect=(50, 60, 480, 361))
        self.assertTrue(row["ok"], row["errors"])
        self.assertEqual(row["buffer"], "480x361")
        self.assertEqual(row["destination"], "640x481")

    def test_normal_two_report_probe_output_is_accepted(self):
        eff = harness.expected_buffer_scale("patched", 0.75)
        startup = make_report(window_dpr=eff, grab=None)
        del startup["grab"]
        final = make_report(window_dpr=eff, grab="480x360")
        log = log_text(trace_text(pref_raw=90, dest=(640, 480), buffer=(480, 360)),
                       [startup, final])
        row = self.run_case(scale=0.75, mode="patched", log=log)
        self.assertTrue(row["ok"], row["errors"])

    def test_warnings_are_reported_without_failing_the_case(self):
        log = consistent_case(0.75, "patched", window_dpr=1.0, grab="640x480")
        row = self.run_case(scale=0.75, mode="patched", log=log)
        self.assertTrue(row["ok"], row["errors"])
        self.assertEqual(row["errors"], [])
        joined = "\n".join(row["warnings"])
        self.assertIn("window_dpr", joined)
        self.assertIn("probe grab", joined)
        self.assertEqual(harness.row_status(row), "warn")

    # -- probe execution failures -----------------------------------------

    def test_failed_probe_execution_fails(self):
        row = self.run_case(returncode=1)
        self.assert_error_contains(row, "probe exited with status 1")

    def test_probe_timeout_fails(self):
        row = self.run_case(timeout=True)
        self.assert_error_contains(row, "probe did not exit within")

    def test_probe_start_failure_fails(self):
        for exc in (OSError("probe binary missing"), ValueError("bad probe arguments")):
            with self.subTest(exc=type(exc).__name__):
                row = self.run_case(start_error=exc)
                self.assert_error_contains(row, f"cannot start probe: {exc}")
                self.assertIsNone(row["metrics"])

    # -- missing / invalid protocol measurements ---------------------------

    def test_missing_wayland_protocol_events_fail(self):
        cases = [
            ("preferred_scale", trace_text(pref_raw=None), "missing wp_fractional_scale_v1.preferred_scale"),
            ("destination", trace_text(dest=None), "missing wp_viewport.set_destination"),
            ("buffer", trace_text(buffer=None), "missing wl_buffer create_buffer/create_immed"),
        ]
        for label, trace, fragment in cases:
            with self.subTest(event=label):
                report = make_report(window_dpr=0.75, grab="480x360")
                log = log_text(trace, [report])
                row = self.run_case(scale=0.75, mode="patched", log=log)
                self.assert_error_contains(row, fragment)

    def test_preferred_scale_mismatch_fails(self):
        log = consistent_case(0.75, "patched")
        log = log.replace("preferred_scale(90)", "preferred_scale(120)")
        row = self.run_case(scale=0.75, mode="patched", log=log)
        self.assert_error_contains(row, "does not match requested scale 0.75")

    def test_invalid_buffer_dimensions_fail(self):
        log = consistent_case(0.75, "patched")
        log = log.replace("0, 480, 360, 1920, 1", "0, 640, 480, 2560, 1")
        row = self.run_case(scale=0.75, mode="patched", log=log)
        self.assert_error_contains(row, "buffer 640x480 does not match expected 480.00x360.00")

    def test_unexpected_native_buffer_in_unpatched_run_fails(self):
        log = consistent_case(0.75, "unpatched")
        log = log.replace("0, 640, 480, 2560, 1", "0, 480, 360, 1920, 1")
        row = self.run_case(scale=0.75, mode="unpatched", log=log)
        self.assert_error_contains(row, "buffer 480x360 does not match expected 640.00x480.00")

    # -- screenshot / crop / analysis failures -----------------------------

    def test_missing_screenshot_fails(self):
        row = self.run_case(capture_error=RuntimeError("screenshot capture failed (spectacle exited with status 1)"))
        self.assert_error_contains(row, "screenshot capture failed")
        self.assertIsNone(row["metrics"])
        self.assertIsNone(row["crop"])

    def test_screenshot_not_created_fails(self):
        row = self.run_case(screenshot=False)
        self.assert_error_contains(row, "screenshot was not created")

    def test_unreadable_screenshot_fails_crop(self):
        row = self.run_case(screenshot=b"this is not a png")
        self.assert_error_contains(row, "probe window crop failed")
        self.assertIsNone(row["metrics"])

    def test_probe_window_not_found_fails(self):
        row = self.run_case(draw_window=False)
        self.assert_error_contains(row, "probe window not found")

    def test_ambiguous_probe_window_fails(self):
        row = self.run_case(extra_rects=((700, 450, 200, 120),))
        self.assert_error_contains(row, "ambiguous probe window")
        self.assert_error_contains(row, "2 candidate windows")

    def test_probe_window_with_wrong_size_fails(self):
        row = self.run_case(window_rect=(50, 60, 300, 200))
        self.assert_error_contains(row, "does not match expected 480.0x360.0")

    def test_sharpness_analysis_failure_fails(self):
        with mock.patch.object(harness.analyzer, "measure", side_effect=ValueError("analysis exploded")):
            row = self.run_case()
        self.assert_error_contains(row, "sharpness analysis failed: analysis exploded")
        self.assertIsNone(row["metrics"])
        self.assertIsNotNone(row["crop"])

    def test_sharpness_analysis_invalid_metrics_fail(self):
        cases = [
            (None, "returned no metrics"),
            ({"grad_x": float("nan"), "grad_y": 1.0, "bright": 1, "mid_grey": 1},
             "returned an invalid grad_x value"),
            ({"grad_x": 1.0, "grad_y": "bad", "bright": 1, "mid_grey": 1},
             "returned an invalid grad_y value"),
            ({"grad_x": 1.0, "grad_y": 1.0, "bright": True, "mid_grey": 1},
             "returned an invalid bright value"),
            ({"grad_x": 1.0, "grad_y": 1.0, "bright": 1, "mid_grey": float("inf")},
             "returned an invalid mid_grey value"),
        ]
        for metrics, fragment in cases:
            with self.subTest(fragment=fragment):
                with mock.patch.object(harness.analyzer, "measure", return_value=metrics):
                    row = self.run_case()
                self.assert_error_contains(row, f"sharpness analysis failed: sharpness analysis {fragment}")
                self.assertIsNone(row["metrics"])

    def test_crop_outside_image_fails_analysis(self):
        # At 25% the valid probe crop is 160x120, smaller than the default 350x90 text crop.
        row = self.run_case(scale=0.25, mode="patched")
        self.assert_error_contains(row, "sharpness analysis failed: crop")

    # -- incomplete / invalid JSON output ----------------------------------

    def test_truncated_json_report_fails(self):
        log = consistent_case(0.75, "patched")
        log += 'QTPROBE_JSON {"qt_version": "6.12.1", "plat'
        row = self.run_case(scale=0.75, mode="patched", log=log)
        self.assert_error_contains(row, "malformed QTPROBE_JSON line")

    def test_missing_json_report_fails(self):
        log = trace_text(pref_raw=90, dest=(640, 480), buffer=(480, 360))
        row = self.run_case(scale=0.75, mode="patched", log=log)
        self.assert_error_contains(row, "probe produced no QTPROBE_JSON report")

    def test_non_object_json_report_fails(self):
        log = consistent_case(0.75, "patched") + "QTPROBE_JSON [1, 2, 3]\n"
        row = self.run_case(scale=0.75, mode="patched", log=log)
        self.assert_error_contains(row, "not a JSON object")

    def test_json_report_missing_required_fields_fails(self):
        for field in ("grab", "window_dpr", "window_logical", "platform", "qt_version"):
            with self.subTest(field=field):
                report = make_report(window_dpr=0.75, grab="480x360")
                del report[field]
                log = log_text(trace_text(pref_raw=90, dest=(640, 480), buffer=(480, 360)),
                               [report])
                row = self.run_case(scale=0.75, mode="patched", log=log)
                self.assert_error_contains(row, f"missing required field(s): {field}")

    def test_invalid_probe_report_values_fail(self):
        cases = [
            ({"platform": "xcb"}, "did not run on the Wayland platform plugin"),
            ({"window_logical": "not-a-size"}, "invalid window_logical"),
            ({"window_logical": "500x400"}, "unexpected logical window size 500x400"),
            ({"window_dpr": "high"}, "invalid window_dpr"),
            ({"window_dpr": True}, "invalid window_dpr"),
            ({"window_dpr": float("nan")}, "invalid window_dpr"),
            ({"window_dpr": float("inf")}, "invalid window_dpr"),
            ({"window_dpr": 10 ** 400}, "invalid window_dpr"),
            ({"grab": "oops"}, "invalid grab"),
        ]
        for override, fragment in cases:
            with self.subTest(override=override):
                log = consistent_case(0.75, "patched", **override)
                row = self.run_case(scale=0.75, mode="patched", log=log)
                self.assert_error_contains(row, fragment)


class CaptureScreenshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.shot = self.dir / "shot.png"

    def test_called_process_error_is_wrapped(self):
        err = subprocess.CalledProcessError(1, ["spectacle"], stderr=b"no display\n")
        with mock.patch.object(harness.subprocess, "run", side_effect=err):
            with self.assertRaises(RuntimeError) as cm:
                harness.capture_screenshot(self.shot)
        self.assertIn("spectacle exited with status 1", str(cm.exception))
        self.assertIn("no display", str(cm.exception))

    def test_timeout_is_wrapped(self):
        err = subprocess.TimeoutExpired(["spectacle"], 30)
        with mock.patch.object(harness.subprocess, "run", side_effect=err):
            with self.assertRaises(RuntimeError) as cm:
                harness.capture_screenshot(self.shot)
        self.assertIn("timed out", str(cm.exception))

    def test_missing_binary_is_wrapped(self):
        with mock.patch.object(harness.subprocess, "run", side_effect=FileNotFoundError("spectacle")):
            with self.assertRaises(RuntimeError) as cm:
                harness.capture_screenshot(self.shot)
        self.assertIn("cannot run spectacle", str(cm.exception))

    def test_success_without_output_file_fails(self):
        with mock.patch.object(harness.subprocess, "run", return_value=None):
            with self.assertRaises(RuntimeError) as cm:
                harness.capture_screenshot(self.shot)
        self.assertIn("was not created", str(cm.exception))

    def test_success_creates_file(self):
        def fake_run(cmd, **kwargs):
            self.shot.write_bytes(b"png")

        with mock.patch.object(harness.subprocess, "run", side_effect=fake_run):
            harness.capture_screenshot(self.shot)
        self.assertTrue(self.shot.exists())


class CropTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)

    def test_thin_component_off_the_seed_grid_is_detected(self):
        # A 10000x1 strip at y=1 never intersects the old stride-3 seed grid.
        img = Image.new("RGB", (10000, 2), (90, 100, 110))
        for x in range(10000):
            img.putpixel((x, 1), harness.PROBE_BG)
        path = self.dir / "thin.png"
        img.save(path)
        crop = harness.crop_probe_window(path)
        self.assertEqual(crop.size, (10000, 1))

    def test_expected_size_is_checked(self):
        path = self.dir / "window.png"
        make_screenshot(path, window_rect=(10, 20, 480, 360))
        self.assertEqual(harness.crop_probe_window(path, expected_size=(480, 360)).size,
                         (480, 360))
        with self.assertRaises(RuntimeError) as cm:
            harness.crop_probe_window(path, expected_size=(640, 480))
        self.assertIn("does not match expected", str(cm.exception))


class ParserTests(unittest.TestCase):
    def test_parse_trace_picks_largest_buffer(self):
        text = (
            "wl_shm_pool#1.create_immed(new id wl_buffer#2, 640, 480, 2560, 0)\n"
            "wl_shm_pool#1.create_buffer(new id wl_buffer#3, 0, 480, 360, 1920, 1)\n"
            "wp_fractional_scale_v1#4.preferred_scale(90)\n"
            "wp_viewport#5.set_destination(640, 480)\n")
        trace = harness.parse_trace(text)
        self.assertEqual(trace["preferred_scale_raw"], 90)
        self.assertEqual(trace["preferred_scale"], 0.75)
        self.assertEqual(trace["destination"], "640x480")
        self.assertEqual(trace["buffer"], "640x480")

    def test_parse_trace_missing_events_are_none(self):
        trace = harness.parse_trace("nothing here\n")
        self.assertEqual(trace, {"preferred_scale_raw": None, "preferred_scale": None,
                                 "destination": None, "buffer": None})

    def test_parse_dims(self):
        self.assertEqual(harness.parse_dims("640x480"), (640, 480))
        self.assertIsNone(harness.parse_dims("640X480"))
        self.assertIsNone(harness.parse_dims(None))
        self.assertIsNone(harness.parse_dims(640))

    def test_expected_buffer_scale(self):
        self.assertEqual(harness.expected_buffer_scale("patched", 0.75), 0.75)
        self.assertEqual(harness.expected_buffer_scale("unpatched", 0.75), 1.0)
        self.assertEqual(harness.expected_buffer_scale("unpatched", 1.25), 1.25)


class MainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.work = self.dir / "work"
        self.work.mkdir()
        self.source = self.dir / "libQt6WaylandClient.so.6.12.1"
        self.source.write_bytes(b"fake library, never read by the patcher mock")
        self.json_out = self.dir / "out.json"
        self.scale_state = {"eDP-1": 1.0}
        self.scale_calls = []
        self.fake_time = FakeTime()
        self.real_install_signal_handlers = harness.install_signal_handlers
        self.real_restore_signal_handlers = harness.restore_signal_handlers

        self.build = types.SimpleNamespace(
            name="Fedora 45 qt6-qtwayland-6.12.1-1.fc45.x86_64",
            build_id="7521a713a3a6d0d686b6e8fb5584304d29af34d2",
            rpm_name="qt6-qtwayland",
            library_filename="libQt6WaylandClient.so.6.12.1",
            patched_sha256="c63712ad8b97f61018229f05be54c171291bee127efbe4ee19dd90ba73e7518a",
        )
        self.plan = types.SimpleNamespace(
            source_sha256="9d773c8733502defba585d5be7d298962131a8f8b21ed92ce99ee0dea5a1c67d",
            build=self.build,
        )

        def fake_set_scale(output, scale):
            self.scale_calls.append((output, scale))
            if getattr(self, "fail_restore", False) and abs(scale - 1.0) < 1e-9:
                return
            self.scale_state[output] = scale

        self.fake_set_scale = fake_set_scale
        self.patches = [
            mock.patch.object(harness, "time", self.fake_time),
            mock.patch.object(harness.tempfile, "mkdtemp", return_value=str(self.work)),
            mock.patch.object(harness.patcher, "_find_system_library", return_value=self.source),
            mock.patch.object(harness.patcher, "validate_binary", return_value=self.plan),
            mock.patch.object(harness.patcher, "default_dest", return_value=self.dir / "patched"),
            mock.patch.object(harness.patcher, "dest_state", return_value="current"),
            mock.patch.object(harness.patcher, "_rpm_query", return_value="6.12.1-1.fc45.x86_64"),
            mock.patch.object(harness, "outputs_and_scales",
                              side_effect=lambda: dict(self.scale_state)),
            mock.patch.object(harness, "set_scale", new=self.fake_set_scale),
            mock.patch.object(harness, "build_probe", return_value=self.dir / "qtprobe"),
            mock.patch.object(harness, "install_signal_handlers", return_value={}),
            mock.patch.object(harness, "restore_signal_handlers", return_value=None),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fail_restore = False

    def make_row(self, scale, mode, errors=None, warnings=None):
        errors = list(errors or [])
        warnings = list(warnings or [])
        return {
            "scale": scale, "mode": mode, "ok": not errors,
            "errors": errors, "warnings": warnings,
            "preferred_scale_raw": round(scale * 120), "preferred_scale": scale,
            "destination": "640x480", "buffer": "480x360",
            "probe": {"window_dpr": scale, "grab": "480x360"},
            "crop": [480, 360],
            "metrics": {"grad_x": 9.0, "grad_y": 7.8, "bright": 200, "mid_grey": 3000},
            "log": str(self.work / f"0-{mode}.log"),
            "screenshot": str(self.work / f"0-{mode}.png"),
        }

    def run_main(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = harness.main(argv)
        return code, out.getvalue(), err.getvalue()

    def default_argv(self):
        return ["--scales", "0.75", "--json-out", str(self.json_out),
                "--seconds", "1", "--shot-delay", "0"]

    def test_success_restores_scale_and_cleans_artifacts(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            (work / "marker.txt").write_text("ran")
            return self.make_row(scale, mode)

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.scale_calls, [("eDP-1", 0.75), ("eDP-1", 1.0)])
        self.assertEqual(self.scale_state["eDP-1"], 1.0)
        self.assertFalse(self.work.exists())
        self.assertIn("all 2 case(s) passed", out)
        payload = json.loads(self.json_out.read_text())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["restored_scale"], 1.0)
        self.assertEqual(len(payload["results"]), 2)

    def test_failed_case_exits_nonzero_and_preserves_artifacts(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            (work / f"{idx}-{mode}.log").write_text("diagnostic log")
            (work / f"{idx}-{mode}.png").write_bytes(b"png bytes")
            if mode == "patched":
                return self.make_row(scale, mode, errors=["probe exited with status 1"])
            return self.make_row(scale, mode)

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 1)
        self.assertEqual(self.scale_calls, [("eDP-1", 0.75), ("eDP-1", 1.0)])
        self.assertTrue(self.work.exists())
        self.assertTrue((self.work / "0-patched.log").exists())
        self.assertTrue((self.work / "0-patched.png").exists())
        self.assertIn("FAIL: patched at 0.75: probe exited with status 1", err)
        self.assertIn("artifacts kept in", out)
        payload = json.loads(self.json_out.read_text())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["failures"], ["patched at 0.75: probe exited with status 1"])

    def test_warnings_only_exit_zero(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            return self.make_row(scale, mode, warnings=["window_dpr 1 differs from expected 0.75"])

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 0)
        self.assertIn("warning: unpatched at 0.75: window_dpr 1 differs from expected 0.75", err)
        self.assertIn("2 warning(s)", out)
        payload = json.loads(self.json_out.read_text())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["warnings"], 2)

    def test_exception_restores_scale_and_preserves_artifacts(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            (work / "partial.log").write_text("partial run")
            raise RuntimeError("probe wrapper exploded")

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 1)
        self.assertEqual(self.scale_calls, [("eDP-1", 0.75), ("eDP-1", 1.0)])
        self.assertEqual(self.scale_state["eDP-1"], 1.0)
        self.assertTrue((self.work / "partial.log").exists())
        self.assertIn("aborted: probe wrapper exploded", err)
        payload = json.loads(self.json_out.read_text())
        self.assertFalse(payload["ok"])
        self.assertTrue(any("aborted: probe wrapper exploded" in f for f in payload["failures"]))

    def test_keyboard_interrupt_restores_scale_and_returns_130(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            raise KeyboardInterrupt

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 130)
        self.assertEqual(self.scale_calls, [("eDP-1", 0.75), ("eDP-1", 1.0)])
        self.assertEqual(self.scale_state["eDP-1"], 1.0)
        self.assertTrue(self.work.exists())
        payload = json.loads(self.json_out.read_text())
        self.assertIn("interrupted by user (KeyboardInterrupt)", payload["failures"])

    def test_system_exit_from_signal_restores_scale(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            raise SystemExit(143)

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 143)
        self.assertEqual(self.scale_calls, [("eDP-1", 0.75), ("eDP-1", 1.0)])
        self.assertEqual(self.scale_state["eDP-1"], 1.0)
        payload = json.loads(self.json_out.read_text())
        self.assertTrue(any("interrupted by signal" in f for f in payload["failures"]))

    def test_scale_set_failure_exits_nonzero_and_still_restores(self):
        calls = {"n": 0}

        def flaky_set_scale(output, scale):
            calls["n"] += 1
            self.scale_calls.append((output, scale))
            if calls["n"] == 1:
                raise RuntimeError("kscreen-doctor exited with status 1: no such output")
            self.scale_state[output] = scale

        with mock.patch.object(harness, "set_scale", new=flaky_set_scale):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 1)
        self.assertEqual(self.scale_calls, [("eDP-1", 0.75), ("eDP-1", 1.0)])
        self.assertIn("failed to set scale 0.75 on eDP-1", err)
        self.assertEqual(self.scale_state["eDP-1"], 1.0)
        self.assertTrue(self.work.exists())

    def test_restore_verification_failure_exits_nonzero(self):
        self.fail_restore = True

        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            return self.make_row(scale, mode)

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 1)
        self.assertIn("scale restore verification failed", err)
        payload = json.loads(self.json_out.read_text())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["restored_scale"], 0.75)

    def test_invalid_scales_are_rejected_without_touching_display(self):
        for scales in ("abc", "", "0.75,-1", "nan", "inf", "0.75,inf"):
            with self.subTest(scales=scales):
                code, out, err = self.run_main(["--scales", scales])
                self.assertEqual(code, 2)
                self.assertEqual(self.scale_calls, [])

    def test_invalid_seconds_or_delay_rejected_without_touching_display(self):
        for argv in (["--seconds", "0"], ["--seconds", "-1"], ["--shot-delay", "-0.5"],
                     ["--shot-delay", "nan"], ["--shot-delay", "inf"]):
            with self.subTest(argv=argv):
                code, out, err = self.run_main(["--scales", "0.75", *argv])
                self.assertEqual(code, 2)
                self.assertEqual(self.scale_calls, [])

    def test_keep_flag_preserves_artifacts_on_success(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            (work / "marker.txt").write_text("ran")
            return self.make_row(scale, mode)

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main([*self.default_argv(), "--keep"])
        self.assertEqual(code, 0, err)
        self.assertTrue((self.work / "marker.txt").exists())
        self.assertIn("artifacts kept in", out)

    def test_json_out_write_failure_exits_nonzero_and_keeps_artifacts(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            (work / "marker.txt").write_text("ran")
            return self.make_row(scale, mode)

        bad_out = self.dir / "missing" / "out.json"
        argv = ["--scales", "0.75", "--json-out", str(bad_out), "--seconds", "1",
                "--shot-delay", "0"]
        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(argv)
        self.assertEqual(code, 1)
        self.assertIn("cannot write JSON output", err)
        self.assertTrue(self.work.exists())
        self.assertIn("artifacts kept in", out)

    def test_print_table_handles_malformed_probe_and_metric_values(self):
        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            row = self.make_row(scale, mode, errors=["probe report has an invalid window_dpr value"])
            row["probe"] = {"window_dpr": "high", "grab": "oops"}
            row["metrics"] = {"grad_x": "bad", "grad_y": None, "bright": "x", "mid_grey": True}
            return row

        with mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)
        self.assertIn("invalid window_dpr", err)
        self.assertIn("qt_dpr", out)
        self.assertTrue(self.work.exists())

    def test_restore_readback_failure_exits_nonzero(self):
        calls = {"n": 0}

        def fake_outputs():
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("kscreen-doctor crashed on readback")
            return dict(self.scale_state)

        def fake_run_case(probe, work, idx, mode, scale, dest, shot_delay, seconds):
            return self.make_row(scale, mode)

        with mock.patch.object(harness, "outputs_and_scales", side_effect=fake_outputs), \
             mock.patch.object(harness, "run_case", new=fake_run_case):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 1)
        self.assertEqual(self.scale_calls, [("eDP-1", 0.75), ("eDP-1", 1.0)])
        self.assertIn("cannot verify restored scale", err)
        payload = json.loads(self.json_out.read_text())
        self.assertFalse(payload["ok"])
        self.assertTrue(any("cannot verify restored scale" in f for f in payload["failures"]))

    def test_unsupported_library_exits_2(self):
        with mock.patch.object(harness.patcher, "validate_binary",
                               side_effect=harness.patcher.ValidationError("unsupported build")):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 2)
        self.assertIn("installed Qt library is not a supported build", err)
        self.assertEqual(self.scale_calls, [])

    def test_stale_patched_copy_exits_2(self):
        with mock.patch.object(harness.patcher, "dest_state", return_value="stale"):
            code, out, err = self.run_main(self.default_argv())
        self.assertEqual(code, 2)
        self.assertIn("is 'stale'", err)
        self.assertEqual(self.scale_calls, [])

    def test_signal_handler_raises_system_exit(self):
        with self.assertRaises(SystemExit) as cm:
            harness._signal_to_exit(15, None)
        self.assertEqual(cm.exception.code, 143)

    def test_signal_handlers_are_installed_and_restored(self):
        before = harness.signal.getsignal(harness.signal.SIGTERM)
        previous = self.real_install_signal_handlers()
        try:
            self.assertIs(harness.signal.getsignal(harness.signal.SIGTERM),
                          harness._signal_to_exit)
        finally:
            self.real_restore_signal_handlers(previous)
        self.assertIs(harness.signal.getsignal(harness.signal.SIGTERM), before)


if __name__ == "__main__":
    unittest.main()
