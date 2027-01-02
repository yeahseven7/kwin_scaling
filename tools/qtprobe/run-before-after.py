#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 KDE Scaling contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reproducible before/after runtime test of the Qt fractional-scaling fix.

For each requested output scale (default 0.75, 0.80, 0.90, 1.00) this script
runs the qtprobe twice on the live KWin Wayland session:

  unpatched - the system Qt Wayland client library
  patched   - the user-local patched copy, loaded through LD_LIBRARY_PATH only

For each run it
  * records the Wayland protocol handshake (preferred_scale from
    wp_fractional_scale_v1, wp_viewport destination, created buffer sizes),
  * records Qt's own report (version, platform plugin, screen DPR, logical
    window size, devicePixelRatio, backing-store grab size),
  * captures the screen with Spectacle, locates the probe window and measures
    the text-region sharpness with analyze-sharpness.py's metrics.

Every measurement is validated; a case fails (non-zero exit code) when the
probe exits unsuccessfully or times out, when expected Wayland events or
probe JSON fields are missing, when the buffer dimensions do not match the
requested scale within rounding tolerance (for the unpatched run the expected
behaviour is the 1x clamp, i.e. max(scale, 1.0)), when the screenshot cannot be
captured or analysed, or when the probe window is missing, ambiguous or has an
unexpected size. Non-fatal inconsistencies are reported as warnings and do not
fail the run. Logs and screenshots are preserved in the temporary work
directory whenever a case fails (or with --keep).

Nothing system-wide is modified: the patched library must already exist in
the user-local destination created by patch-qt-wayland-fractional-scale.py,
and the original output scale is restored at the end, including on exceptions
and interruptions (SIGTERM/SIGHUP/KeyboardInterrupt).

Exit codes: 0 = all cases passed (warnings allowed), 1 = one or more cases
failed or the run aborted with an internal error, 2 = precondition/usage
error, 130 = interrupted by SIGINT (KeyboardInterrupt), 128+signal = terminated
by SIGTERM/SIGHUP (143/129).

Requires: kscreen-doctor, spectacle, g++, pkg-config, Qt6 dev packages,
Pillow, numpy, and the patched user-local library.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PATCHER_PATH = ROOT / "tools" / "patch-qt-wayland-fractional-scale.py"
ANALYZER_PATH = HERE / "analyze-sharpness.py"
PROBE_SRC = HERE / "qtprobe.cpp"
DEFAULT_CROP = (10, 10, 360, 100)
PROBE_BG = (24, 24, 28)
PROBE_LOGICAL = (640, 480)
MIN_WINDOW_AREA = 10000
LOGICAL_SIZE_TOLERANCE_PX = 1
WINDOW_SIZE_TOLERANCE_PX = 2
BUFFER_TOLERANCE_PX = 1.0
PREFERRED_SCALE_TOLERANCE = 0.005
DPR_TOLERANCE = 0.01
REQUIRED_PROBE_FIELDS = ("qt_version", "platform", "window_logical", "window_dpr", "grab")


def load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


patcher = load_module("qt_patch_tool", PATCHER_PATH)
analyzer = load_module("qt_analyze_sharpness", ANALYZER_PATH)


class ProbeOutputError(ValueError):
    """The Qt probe's QTPROBE_JSON output is missing or malformed."""


def kscreen_text() -> str:
    out = subprocess.run(["kscreen-doctor", "-o"], capture_output=True, text=True,
                         check=True).stdout
    return re.sub(r"\x1b\[[0-9;]*m", "", out)


def outputs_and_scales() -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    current = None
    for line in kscreen_text().splitlines():
        m = re.match(r"Output:\s*\d+\s+(\S+)", line)
        if m:
            current = m.group(1)
            result[current] = None
            continue
        if current:
            m = re.search(r"Scale:\s*([0-9.]+)", line)
            if m:
                result[current] = float(m.group(1))
    return result


def set_scale(output: str, scale: float) -> None:
    result = subprocess.run(["kscreen-doctor", f"output.{output}.scale.{scale}"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            f"kscreen-doctor exited with status {result.returncode}"
            + (f": {detail}" if detail else ""))


def build_probe(work: pathlib.Path) -> pathlib.Path:
    flags = subprocess.check_output(
        ["pkg-config", "--cflags", "--libs", "Qt6Widgets", "Qt6Gui", "Qt6Core"], text=True).split()
    out = work / "qtprobe"
    subprocess.run(["g++", "-O2", "-fPIC", str(PROBE_SRC), "-o", str(out), *flags],
                   check=True)
    return out


def capture_screenshot(shot: pathlib.Path) -> None:
    try:
        subprocess.run(["spectacle", "-b", "-n", "-f", "-o", str(shot)],
                       check=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"screenshot capture timed out after {exc.timeout:g}s") from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        detail = (stderr or "").strip()
        raise RuntimeError(
            f"screenshot capture failed (spectacle exited with status {exc.returncode})"
            + (f": {detail}" if detail else "")) from exc
    except OSError as exc:
        raise RuntimeError(f"screenshot capture failed: cannot run spectacle: {exc}") from exc
    if not shot.exists() or shot.stat().st_size == 0:
        raise RuntimeError(f"screenshot was not created: {shot}")


def crop_probe_window(shot_path: pathlib.Path, expected_size: tuple[float, float] | None = None):
    from PIL import Image
    import numpy as np

    try:
        with Image.open(shot_path) as raw:
            img = raw.convert("RGB")
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot read screenshot {shot_path}: {exc}") from exc
    a = np.asarray(img).astype(np.int16)
    mask = (np.abs(a - np.array(PROBE_BG, dtype=np.int16)).sum(axis=2) <= 3)
    h, w = mask.shape
    seen = np.zeros((h, w), dtype=bool)
    candidates = []
    ys, xs = np.nonzero(mask)
    for y, x in zip(ys.tolist(), xs.tolist()):
        if seen[y, x]:
            continue
        stack = [(y, x)]
        seen[y, x] = True
        minx = maxx = x
        miny = maxy = y
        n = 0
        while stack:
            cy, cx = stack.pop()
            n += 1
            if cx < minx: minx = cx
            if cx > maxx: maxx = cx
            if cy < miny: miny = cy
            if cy > maxy: maxy = cy
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                ny, nx = cy + dy, cx + dx
                if 0 <= ny < h and 0 <= nx < w and not seen[ny, nx] and mask[ny, nx]:
                    seen[ny, nx] = True
                    stack.append((ny, nx))
        if n >= MIN_WINDOW_AREA:
            candidates.append((n, minx, maxx, miny, maxy))
    if not candidates:
        raise RuntimeError(f"probe window not found in {shot_path}")
    if len(candidates) > 1:
        boxes = ", ".join(
            f"{maxx - minx + 1}x{maxy - miny + 1} at ({minx},{miny})"
            for _, minx, maxx, miny, maxy in sorted(candidates, reverse=True))
        raise RuntimeError(
            f"ambiguous probe window in {shot_path}: {len(candidates)} candidate windows ({boxes})")
    _, minx, maxx, miny, maxy = candidates[0]
    crop_w, crop_h = maxx - minx + 1, maxy - miny + 1
    if expected_size is not None:
        exp_w, exp_h = expected_size
        if (abs(crop_w - exp_w) > WINDOW_SIZE_TOLERANCE_PX
                or abs(crop_h - exp_h) > WINDOW_SIZE_TOLERANCE_PX):
            raise RuntimeError(
                f"probe window size {crop_w}x{crop_h} in {shot_path} does not match expected "
                f"{exp_w:.1f}x{exp_h:.1f} (tolerance ±{WINDOW_SIZE_TOLERANCE_PX} px)")
    return img.crop((minx, miny, maxx + 1, maxy + 1))


def parse_dims(value) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"(\d+)x(\d+)", value)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def parse_trace(text: str) -> dict:
    out: dict = {}
    preferred = re.findall(r"preferred_scale\((\d+)\)", text)
    out["preferred_scale_raw"] = int(preferred[-1]) if preferred else None
    out["preferred_scale"] = (round(int(preferred[-1]) / 120.0, 4) if preferred else None)
    dest = re.findall(r"set_destination\((\d+), (\d+)\)", text)
    out["destination"] = f"{dest[-1][0]}x{dest[-1][1]}" if dest else None
    bufs = re.findall(r"create_buffer\(new id wl_buffer#\d+, \d+, (\d+), (\d+),", text)
    bufs += re.findall(r"create_immed\(new id wl_buffer#\d+, (\d+), (\d+),", text)
    tuples = [(int(a), int(b)) for a, b in bufs]
    if tuples:
        bw, bh = max(tuples, key=lambda t: t[0] * t[1])
        out["buffer"] = f"{bw}x{bh}"
    else:
        out["buffer"] = None
    return out


def parse_probe_reports(text: str) -> list[dict]:
    reports: list[dict] = []
    for line in text.splitlines():
        if not line.startswith("QTPROBE_JSON "):
            continue
        payload = line[len("QTPROBE_JSON "):].strip()
        try:
            report = json.loads(payload)
        except ValueError as exc:
            raise ProbeOutputError(f"malformed QTPROBE_JSON line: {exc}") from exc
        if not isinstance(report, dict):
            raise ProbeOutputError("QTPROBE_JSON payload is not a JSON object")
        reports.append(report)
    return reports


def expected_buffer_scale(mode: str, scale: float) -> float:
    # Unpatched Qt 6.12 clamps the preferred scale to >= 1.0, so at sub-100%
    # scales it renders a 1x buffer; patched Qt uses the requested scale.
    return scale if mode == "patched" else max(scale, 1.0)


def _is_finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def validate_trace(trace: dict, mode: str, scale: float) -> list[str]:
    errors: list[str] = []
    pref_raw = trace.get("preferred_scale_raw")
    pref = trace.get("preferred_scale")
    if pref_raw is None or pref is None:
        errors.append("Wayland trace is missing wp_fractional_scale_v1.preferred_scale")
    elif abs(pref - scale) > PREFERRED_SCALE_TOLERANCE:
        errors.append(
            f"preferred_scale {pref:g} (raw {pref_raw}) does not match requested scale {scale:g}")
    dest = parse_dims(trace.get("destination"))
    if dest is None:
        errors.append("Wayland trace is missing wp_viewport.set_destination")
    buf = parse_dims(trace.get("buffer"))
    if buf is None:
        errors.append("Wayland trace is missing wl_buffer create_buffer/create_immed")
    if dest is not None and buf is not None:
        eff = expected_buffer_scale(mode, scale)
        exp_w, exp_h = dest[0] * eff, dest[1] * eff
        if (abs(buf[0] - exp_w) > BUFFER_TOLERANCE_PX
                or abs(buf[1] - exp_h) > BUFFER_TOLERANCE_PX):
            if mode == "patched":
                expectation = f"requested scale {scale:g}"
            else:
                expectation = f"unpatched 1x clamp max(scale, 1.0) = {eff:g}"
            errors.append(
                f"buffer {buf[0]}x{buf[1]} does not match expected {exp_w:.2f}x{exp_h:.2f} "
                f"(destination {dest[0]}x{dest[1]} x {expectation}, "
                f"tolerance ±{BUFFER_TOLERANCE_PX:g} px)")
    return errors


def validate_probe_report(report: dict, mode: str, scale: float) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    missing = [key for key in REQUIRED_PROBE_FIELDS if key not in report]
    if missing:
        errors.append("probe report is missing required field(s): " + ", ".join(missing))
        return errors, warnings
    if report.get("platform") != "wayland":
        errors.append(
            f"probe did not run on the Wayland platform plugin (platform={report.get('platform')!r})")
    logical = parse_dims(report.get("window_logical"))
    if logical is None:
        errors.append(f"probe report has an invalid window_logical value: {report.get('window_logical')!r}")
    else:
        lw, lh = logical
        if (abs(lw - PROBE_LOGICAL[0]) > LOGICAL_SIZE_TOLERANCE_PX
                or abs(lh - PROBE_LOGICAL[1]) > LOGICAL_SIZE_TOLERANCE_PX):
            errors.append(
                f"unexpected logical window size {lw}x{lh} "
                f"(expected about {PROBE_LOGICAL[0]}x{PROBE_LOGICAL[1]})")
    dpr = report.get("window_dpr")
    if not _is_finite_number(dpr):
        errors.append(f"probe report has an invalid window_dpr value: {dpr!r}")
    else:
        expected_dpr = expected_buffer_scale(mode, scale)
        if abs(float(dpr) - expected_dpr) > DPR_TOLERANCE:
            warnings.append(f"window_dpr {dpr:g} differs from expected {expected_dpr:g}")
    grab = parse_dims(report.get("grab"))
    if grab is None:
        errors.append(f"probe report has an invalid grab value: {report.get('grab')!r}")
    return errors, warnings


def start_probe(probe: pathlib.Path, prefix: pathlib.Path, seconds: int,
                log_path: pathlib.Path, dest: pathlib.Path, mode: str):
    env = os.environ.copy()
    env["WAYLAND_DEBUG"] = "1"
    if mode == "patched":
        existing = env.get("LD_LIBRARY_PATH")
        env["LD_LIBRARY_PATH"] = str(dest) + (":" + existing if existing else "")
    with open(log_path, "w") as fh:
        return subprocess.Popen([str(probe), str(prefix), str(seconds)],
                                stdout=fh, stderr=subprocess.STDOUT, env=env)


def run_case(probe, work: pathlib.Path, idx: str, mode: str, scale: float,
             dest: pathlib.Path, shot_delay: float, seconds: int) -> dict:
    prefix = work / f"{idx}-{mode}"
    log_path = work / f"{idx}-{mode}.log"
    shot = work / f"{idx}-{mode}.png"
    crop_path = work / f"{idx}-{mode}-crop.png"
    errors: list[str] = []
    warnings: list[str] = []
    trace: dict = {"preferred_scale_raw": None, "preferred_scale": None,
                   "destination": None, "buffer": None}
    probe_json: dict | None = None
    crop_size = None
    metrics = None

    proc = None
    timed_out = False
    try:
        proc = start_probe(probe, prefix, seconds, log_path, dest, mode)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        errors.append(f"cannot start probe: {exc}")

    if proc is not None:
        try:
            time.sleep(shot_delay)
            try:
                capture_screenshot(shot)
            except RuntimeError as exc:
                errors.append(str(exc))
            else:
                if not shot.exists() or shot.stat().st_size == 0:
                    errors.append(f"screenshot was not created: {shot}")
            try:
                proc.wait(timeout=seconds + 15)
            except subprocess.TimeoutExpired:
                timed_out = True
        finally:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        if timed_out:
            errors.append(f"probe did not exit within {seconds + 15}s (killed)")
        elif proc.returncode != 0:
            errors.append(f"probe exited with status {proc.returncode}")

        if log_path.exists():
            text = log_path.read_text(errors="replace")
        else:
            text = ""
            errors.append(f"probe log was not created: {log_path}")

        trace = parse_trace(text)
        errors.extend(validate_trace(trace, mode, scale))

        try:
            reports = parse_probe_reports(text)
        except ProbeOutputError as exc:
            errors.append(str(exc))
            reports = []
        if not reports:
            if not any("QTPROBE_JSON" in e for e in errors):
                errors.append("probe produced no QTPROBE_JSON report")
        else:
            probe_json = reports[-1]
            report_errors, report_warnings = validate_probe_report(probe_json, mode, scale)
            errors.extend(report_errors)
            warnings.extend(report_warnings)
            buf = parse_dims(trace.get("buffer"))
            grab = parse_dims(probe_json.get("grab"))
            if buf and grab and (abs(buf[0] - grab[0]) > 1 or abs(buf[1] - grab[1]) > 1):
                warnings.append(
                    f"probe grab {grab[0]}x{grab[1]} differs from Wayland buffer {buf[0]}x{buf[1]}")

        if shot.exists() and shot.stat().st_size > 0:
            expected = (PROBE_LOGICAL[0] * scale, PROBE_LOGICAL[1] * scale)
            try:
                crop = crop_probe_window(shot, expected_size=expected)
                crop.save(crop_path)
                crop_size = crop.size
            except (RuntimeError, ValueError, OSError) as exc:
                errors.append(f"probe window crop failed: {exc}")
            if crop_size is not None:
                try:
                    from PIL import Image
                    import numpy as np
                    with Image.open(crop_path) as crop_img:
                        arr = np.asarray(crop_img.convert("L"), dtype=np.float64)
                    metrics = analyzer.measure(arr, DEFAULT_CROP)
                    if not isinstance(metrics, dict):
                        raise ValueError("sharpness analysis returned no metrics")
                    for key in ("grad_x", "grad_y", "bright", "mid_grey"):
                        value = metrics.get(key)
                        if not _is_finite_number(value):
                            raise ValueError(f"sharpness analysis returned an invalid {key} value: {value!r}")
                except Exception as exc:
                    metrics = None
                    errors.append(f"sharpness analysis failed: {exc}")

    return {
        "scale": scale,
        "mode": mode,
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "preferred_scale_raw": trace["preferred_scale_raw"],
        "preferred_scale": trace["preferred_scale"],
        "destination": trace["destination"],
        "buffer": trace["buffer"],
        "probe": probe_json,
        "crop": list(crop_size) if crop_size else None,
        "metrics": metrics,
        "log": str(log_path),
        "screenshot": str(shot),
    }


def row_status(row: dict) -> str:
    if row.get("errors"):
        return "FAIL"
    if row.get("warnings"):
        return "warn"
    return "ok"


def report_row_issues(row: dict) -> None:
    label = f"{row['mode']} at {row['scale']:g}"
    for warning in row.get("warnings", []):
        print(f"warning: {label}: {warning}", file=sys.stderr)
    for error in row.get("errors", []):
        print(f"FAIL: {label}: {error}", file=sys.stderr)


def _format_number(value, spec: str) -> str:
    return format(value, spec) if _is_finite_number(value) else "-"


def print_table(rows: list[dict]) -> None:
    cols = ["scale", "mode", "pref", "dest", "buffer", "qt_dpr", "grab",
            "grad_x", "grad_y", "bright", "mid_grey", "status"]
    print("  ".join(f"{c:>8}" for c in cols))
    for r in rows:
        probe = r.get("probe") or {}
        m = r.get("metrics") or {}
        scale = r.get("scale")
        pref = r.get("preferred_scale")
        vals = [
            f"{scale:g}" if _is_finite_number(scale) else "-",
            str(r.get("mode", "-")),
            f"{pref}" if _is_finite_number(pref) else "-",
            r.get("destination") or "-",
            r.get("buffer") or "-",
            _format_number(probe.get("window_dpr"), "g"),
            str(probe.get("grab", "-")) if probe.get("grab") is not None else "-",
            _format_number(m.get("grad_x"), ".2f"),
            _format_number(m.get("grad_y"), ".2f"),
            _format_number(m.get("bright"), "g"),
            _format_number(m.get("mid_grey"), "g"),
            row_status(r),
        ]
        print("  ".join(f"{v:>8}" for v in vals))


def _signal_to_exit(signum, frame):
    raise SystemExit(128 + signum)


def install_signal_handlers() -> dict:
    previous: dict = {}
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _signal_to_exit)
        except (ValueError, OSError):
            previous.pop(sig, None)
    return previous


def restore_signal_handlers(previous: dict) -> None:
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scales", default="0.75,0.80,0.90,1.00",
                    help="comma-separated output scales to test (default: %(default)s)")
    ap.add_argument("--output", default=None, help="output connector name (default: auto)")
    ap.add_argument("--seconds", type=int, default=6, help="probe lifetime in seconds")
    ap.add_argument("--shot-delay", type=float, default=2.5,
                    help="seconds to wait before the screenshot")
    ap.add_argument("--json-out", type=pathlib.Path, default=None)
    ap.add_argument("--keep", action="store_true", help="keep logs/screenshots (shows temp dir)")
    args = ap.parse_args(argv)

    try:
        scales = [float(x) for x in args.scales.split(",") if x.strip()]
    except ValueError:
        print("error: --scales must be a comma-separated list of numbers", file=sys.stderr)
        return 2
    if not scales:
        print("error: no scales given", file=sys.stderr)
        return 2
    if any(not math.isfinite(s) or s <= 0 for s in scales):
        print("error: scales must be finite positive numbers", file=sys.stderr)
        return 2
    if args.seconds < 1:
        print("error: --seconds must be at least 1", file=sys.stderr)
        return 2
    if not math.isfinite(args.shot_delay) or args.shot_delay < 0:
        print("error: --shot-delay must be a finite non-negative number", file=sys.stderr)
        return 2

    # environment / compatibility gate
    try:
        source = patcher._find_system_library()
        data = source.read_bytes()
        plan = patcher.validate_binary(data, str(source))
    except (patcher.ValidationError, OSError) as exc:
        print(f"error: installed Qt library is not a supported build: {exc}", file=sys.stderr)
        return 2
    dest = patcher.default_dest()
    state = patcher.dest_state(dest, plan.source_sha256)
    if state != "current":
        print(f"error: patched user-local copy at {dest} is {state!r}; "
              f"run tools/patch-qt-wayland-fractional-scale.py first", file=sys.stderr)
        return 2
    env_info = {
        "library": str(source),
        "library_sha256": plan.source_sha256,
        "build_id": plan.build.build_id,
        "supported_build": plan.build.name,
        "rpm": patcher._rpm_query(plan.build.rpm_name),
        "patched_dir": str(dest),
        "patched_file": plan.build.library_filename,
        "patched_sha256": plan.build.patched_sha256,
    }
    print("environment:", json.dumps(env_info, indent=2))

    try:
        outputs = outputs_and_scales()
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"error: cannot query outputs with kscreen-doctor: {exc}", file=sys.stderr)
        return 2
    if args.output:
        if args.output not in outputs:
            print(f"error: output {args.output!r} not found (available: {', '.join(outputs)})",
                  file=sys.stderr)
            return 2
        output = args.output
    else:
        if len(outputs) != 1:
            print(f"error: cannot auto-select output (found: {', '.join(outputs)}); pass --output",
                  file=sys.stderr)
            return 2
        output = next(iter(outputs))
    original_scale = outputs[output]
    if original_scale is None:
        print(f"error: cannot read the current scale of output {output}", file=sys.stderr)
        return 2

    work = pathlib.Path(tempfile.mkdtemp(prefix="qtprobe-before-after-"))
    keep_work = bool(args.keep)
    rows: list[dict] = []
    failures: list[str] = []
    restore_error: str | None = None
    restored_scale: float | None = None
    exit_code = 0
    scale_attempted = False
    previous_handlers = install_signal_handlers()
    try:
        try:
            probe = build_probe(work)
            for i, scale in enumerate(scales):
                scale_attempted = True
                try:
                    set_scale(output, scale)
                except (subprocess.SubprocessError, OSError, RuntimeError) as exc:
                    failures.append(f"failed to set scale {scale:g} on {output}: {exc}")
                    print(f"FAIL: failed to set scale {scale:g} on {output}: {exc}", file=sys.stderr)
                    break
                time.sleep(0.8)
                actual = outputs_and_scales().get(output)
                if actual is None or abs(actual - scale) > 1e-3:
                    failures.append(f"failed to set scale {scale:g} on {output} (got {actual})")
                    print(f"FAIL: failed to set scale {scale:g} on {output} (got {actual})",
                          file=sys.stderr)
                    break
                for mode in ("unpatched", "patched"):
                    row = run_case(probe, work, f"{i}", mode, scale, dest,
                                   args.shot_delay, args.seconds)
                    rows.append(row)
                    report_row_issues(row)
                    for error in row["errors"]:
                        failures.append(f"{mode} at {scale:g}: {error}")
        finally:
            if scale_attempted:
                try:
                    set_scale(output, original_scale)
                except Exception as exc:
                    restore_error = f"failed to restore scale {original_scale:g} on {output}: {exc}"
                else:
                    time.sleep(0.5)
                    try:
                        restored_scale = outputs_and_scales().get(output)
                    except Exception as exc:
                        restore_error = (
                            f"cannot verify restored scale {original_scale:g} on {output}: {exc}")
                    else:
                        if restored_scale is None or abs(restored_scale - original_scale) > 1e-3:
                            restore_error = (
                                f"scale restore verification failed: expected {original_scale:g} "
                                f"on {output}, got {restored_scale}")
                if restore_error:
                    failures.append(restore_error)
                    print(f"FAIL: {restore_error}", file=sys.stderr)
    except KeyboardInterrupt:
        keep_work = True
        failures.append("interrupted by user (KeyboardInterrupt)")
        exit_code = 130
    except SystemExit as exc:
        keep_work = True
        code = exc.code if isinstance(exc.code, int) and exc.code != 0 else 1
        failures.append(f"interrupted by signal (exit {code})")
        exit_code = code
    except Exception as exc:
        keep_work = True
        failures.append(f"aborted: {exc}")
        print(f"FAIL: aborted: {exc}", file=sys.stderr)
    finally:
        restore_signal_handlers(previous_handlers)

    warnings_total = sum(len(r.get("warnings", [])) for r in rows)
    if rows:
        print()
        print_table(rows)
    if failures:
        print(f"\n{len(failures)} failure(s), {warnings_total} warning(s)", file=sys.stderr)
        keep_work = True
    else:
        print(f"\nall {len(rows)} case(s) passed, {warnings_total} warning(s)")
    if args.json_out:
        payload = {
            "environment": env_info,
            "output": output,
            "original_scale": original_scale,
            "restored_scale": restored_scale,
            "ok": not failures,
            "failures": failures,
            "warnings": warnings_total,
            "results": rows,
        }
        try:
            args.json_out.write_text(json.dumps(payload, indent=2) + "\n")
            print(f"\nJSON written to {args.json_out}")
        except OSError as exc:
            message = f"cannot write JSON output {args.json_out}: {exc}"
            failures.append(message)
            print(f"FAIL: {message}", file=sys.stderr)
            keep_work = True
    if keep_work:
        print(f"\nartifacts kept in {work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    if failures and exit_code == 0:
        exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
