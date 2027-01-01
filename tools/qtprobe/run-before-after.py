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

Nothing system-wide is modified: the patched library must already exist in
the user-local destination created by patch-qt-wayland-fractional-scale.py,
and the original output scale is restored at the end.

Requires: kscreen-doctor, spectacle, g++, pkg-config, Qt6 dev packages,
Pillow, numpy, and the patched user-local library.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import re
import shutil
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


def load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


patcher = load_module("qt_patch_tool", PATCHER_PATH)
analyzer = load_module("qt_analyze_sharpness", ANALYZER_PATH)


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
    subprocess.run(["kscreen-doctor", f"output.{output}.scale.{scale}"], check=True,
                   capture_output=True, text=True)


def build_probe(work: pathlib.Path) -> pathlib.Path:
    flags = subprocess.check_output(
        ["pkg-config", "--cflags", "--libs", "Qt6Widgets", "Qt6Gui", "Qt6Core"], text=True).split()
    out = work / "qtprobe"
    subprocess.run(["g++", "-O2", "-fPIC", str(PROBE_SRC), "-o", str(out), *flags],
                   check=True)
    return out


def crop_probe_window(shot_path: pathlib.Path):
    from PIL import Image
    import numpy as np

    img = Image.open(shot_path).convert("RGB")
    a = np.asarray(img).astype(np.int16)
    mask = (np.abs(a - np.array(PROBE_BG, dtype=np.int16)).sum(axis=2) <= 3)
    h, w = mask.shape
    seen = np.zeros((h, w), dtype=bool)
    best = None
    for y in range(0, h, 3):
        for x in range(0, w, 3):
            if not mask[y, x] or seen[y, x]:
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
            if best is None or n > best[0]:
                best = (n, minx, maxx, miny, maxy)
    if best is None or best[0] < 10000:
        raise RuntimeError(f"probe window not found in {shot_path}")
    _, minx, maxx, miny, maxy = best
    return img.crop((minx, miny, maxx + 1, maxy + 1))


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


def parse_probe_json(text: str) -> dict | None:
    last = None
    for line in text.splitlines():
        if line.startswith("QTPROBE_JSON "):
            try:
                last = json.loads(line[len("QTPROBE_JSON "):])
            except ValueError:
                continue
    return last


def run_case(probe, work: pathlib.Path, idx: str, mode: str, scale: float,
             dest: pathlib.Path, shot_delay: float, seconds: int) -> dict:
    prefix = work / f"{idx}-{mode}"
    log_path = work / f"{idx}-{mode}.log"
    env = os.environ.copy()
    env["WAYLAND_DEBUG"] = "1"
    if mode == "patched":
        existing = env.get("LD_LIBRARY_PATH")
        env["LD_LIBRARY_PATH"] = str(dest) + (":" + existing if existing else "")
    with open(log_path, "w") as fh:
        proc = subprocess.Popen([str(probe), str(prefix), str(seconds)],
                                stdout=fh, stderr=subprocess.STDOUT, env=env)
    try:
        time.sleep(shot_delay)
        shot = work / f"{idx}-{mode}.png"
        subprocess.run(["spectacle", "-b", "-n", "-f", "-o", str(shot)],
                       check=True, capture_output=True, timeout=30)
        proc.wait(timeout=seconds + 15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    text = log_path.read_text(errors="replace")
    trace = parse_trace(text)
    probe_json = parse_probe_json(text)

    crop_path = work / f"{idx}-{mode}-crop.png"
    metrics = None
    crop_size = None
    try:
        crop = crop_probe_window(shot)
        crop.save(crop_path)
        crop_size = crop.size
        from PIL import Image
        import numpy as np
        arr = np.asarray(Image.open(crop_path).convert("L"), dtype=np.float64)
        metrics = analyzer.measure(arr, DEFAULT_CROP)
    except (RuntimeError, ValueError) as exc:
        print(f"  warning: {mode} at {scale}: {exc}", file=sys.stderr)

    return {
        "scale": scale,
        "mode": mode,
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


def print_table(rows: list[dict]) -> None:
    cols = ["scale", "mode", "pref", "dest", "buffer", "qt_dpr", "grab",
            "grad_x", "grad_y", "bright", "mid_grey"]
    print("  ".join(f"{c:>8}" for c in cols))
    for r in rows:
        probe = r["probe"] or {}
        m = r["metrics"] or {}
        vals = [
            f"{r['scale']:g}", r["mode"],
            f"{r['preferred_scale']}" if r["preferred_scale"] is not None else "-",
            r["destination"] or "-",
            r["buffer"] or "-",
            f"{probe.get('window_dpr', float('nan')):g}" if "window_dpr" in probe else "-",
            probe.get("grab", "-"),
            f"{m.get('grad_x', float('nan')):.2f}" if m else "-",
            f"{m.get('grad_y', float('nan')):.2f}" if m else "-",
            str(m.get("bright", "-")) if m else "-",
            str(m.get("mid_grey", "-")) if m else "-",
        ]
        print("  ".join(f"{v:>8}" for v in vals))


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

    scales = [float(x) for x in args.scales.split(",") if x.strip()]
    if not scales:
        sys.exit("no scales given")

    # environment / compatibility gate
    try:
        source = patcher._find_system_library()
        data = source.read_bytes()
        plan = patcher.validate_binary(data, str(source))
    except patcher.ValidationError as exc:
        sys.exit(f"installed Qt library is not a supported build: {exc}")
    dest = patcher.default_dest()
    state = patcher.dest_state(dest, plan.source_sha256)
    if state != "current":
        sys.exit(f"patched user-local copy at {dest} is {state!r}; "
                 f"run tools/patch-qt-wayland-fractional-scale.py first")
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

    outputs = outputs_and_scales()
    if args.output:
        if args.output not in outputs:
            sys.exit(f"output {args.output!r} not found (available: {', '.join(outputs)})")
        output = args.output
    else:
        if len(outputs) != 1:
            sys.exit(f"cannot auto-select output (found: {', '.join(outputs)}); pass --output")
        output = next(iter(outputs))
    original_scale = outputs[output]
    if original_scale is None:
        sys.exit(f"cannot read the current scale of output {output}")

    work = pathlib.Path(tempfile.mkdtemp(prefix="qtprobe-before-after-"))
    try:
        probe = build_probe(work)
        rows: list[dict] = []
        try:
            for i, scale in enumerate(scales):
                set_scale(output, scale)
                time.sleep(0.8)
                actual = outputs_and_scales().get(output)
                if actual is None or abs(actual - scale) > 1e-3:
                    sys.exit(f"failed to set scale {scale} on {output} (got {actual})")
                for mode in ("unpatched", "patched"):
                    row = run_case(probe, work, f"{i}", mode, scale, dest,
                                   args.shot_delay, args.seconds)
                    rows.append(row)
        finally:
            set_scale(output, original_scale)
            time.sleep(0.5)

        print()
        print_table(rows)
        if args.json_out:
            payload = {"environment": env_info, "output": output,
                       "original_scale": original_scale, "results": rows}
            args.json_out.write_text(json.dumps(payload, indent=2) + "\n")
            print(f"\nJSON written to {args.json_out}")
        if args.keep:
            print(f"\nartifacts kept in {work}")
            work = None  # type: ignore[assignment]
        return 0
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
