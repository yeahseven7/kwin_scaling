# qtprobe - Qt fractional-scale probe

Small Qt 6 test program used for the measurements in
`docs/ROOT_CAUSE_REPORT.md` and `docs/PROTOTYPE_QT_FRACTIONAL_SCALE_FIX.md`.

It draws a fixed text block and hairlines into a 640x480 logical window, prints
the screen geometry, devicePixelRatio and window size, and (when given a number
of seconds) saves its own backing-store grab as `<prefix>-grab.png` so that the
Qt-rendered buffer can be compared with what ends up on the display.

## Build

```bash
g++ -O2 -fPIC qtprobe.cpp -o qtprobe $(pkg-config --cflags --libs Qt6Widgets Qt6Gui Qt6Core)
g++ -O2 -fPIC native075.cpp -o native075 $(pkg-config --cflags --libs Qt6Gui Qt6Core)
```

`native075` renders the same content flat into a 480x360 image (a 0.75 raster)
as a reference for the shrunken-buffer comparison.

## Run

```bash
# 1. set the test scale
kscreen-doctor output.eDP-1.scale.0.75

# 2. capture the protocol handshake (buffer/destination sizes)
WAYLAND_DEBUG=1 ./qtprobe probe 5 > trace.log
grep -E 'preferred_scale|set_destination' trace.log
grep -E 'create_buffer' trace.log        # buffer w x h

# 3. while it is running, take a screenshot (spectacle on KWin; grim needs wlr-screencopy)
spectacle -b -n -f -o shot.png

# 4. restore the scale
kscreen-doctor output.eDP-1.scale.1
```

The Qt grab is `probe-grab.png` (640x480 in the unpatched case, 480x360 with
the patched library); `./native075 native.png` produces the 0.75-raster
reference.

## Probe output

On stdout the probe prints a single `QTPROBE_JSON {...}` line at startup and
again when the grab is saved:

- `qt_version`, `platform` (e.g. `wayland`), `screen`, `screen_geometry`
  (logical), `screen_dpr`, `logical_dpi`, `physical_dpi`
- `window_logical` (logical window size), `window_dpr` (devicePixelRatio Qt
  reports for the window)
- `grab` (backing-store image size in device pixels)

The fractional scale itself (`wp_fractional_scale_v1.preferred_scale`) and the
buffer/destination sizes come from the `WAYLAND_DEBUG=1` trace.

## Before/after runtime test

`run-before-after.py` automates the whole comparison on the live KWin session:
for each requested scale it runs the probe once with the system library and
once with the user-local patched copy (`LD_LIBRARY_PATH` only), captures the
Wayland trace, Spectacle screenshot crop and metrics, then restores the
original scale. It refuses to run unless the patcher reports the installed
library as a supported build and the user-local patched copy as `current`.

```bash
# requires the patched copy from tools/patch-qt-wayland-fractional-scale.py
python3 run-before-after.py --scales 0.75,0.80,0.90,1.00 \
    --json-out results.json
```

It needs `kscreen-doctor`, `spectacle`, `g++`, `pkg-config`, the Qt6 dev
packages, Pillow and numpy. The measured results are recorded in
`docs/PROTOTYPE_QT_FRACTIONAL_SCALE_FIX.md`.

### Validation and failure handling

Every case is validated before it is counted as a pass; incomplete
measurements are never accepted silently. A case fails when:

- the Qt probe exits with a non-zero status, does not exit within
  `--seconds + 15` s, or cannot be started;
- the Wayland trace lacks `wp_fractional_scale_v1.preferred_scale`,
  `wp_viewport.set_destination` or a `wl_buffer` creation event, or the
  preferred scale does not match the requested output scale;
- the reported buffer dimensions do not match the destination multiplied by
  the expected scale within ±1 px rounding tolerance. For `patched` runs the
  expected scale is the requested output scale; for `unpatched` runs it is
  the documented Qt 6.12 clamp `max(scale, 1.0)` (so a 1x buffer at 0.75 is
  expected before the patch, and a native 0.75 buffer there is flagged as an
  unexpected change);
- the probe log has no `QTPROBE_JSON` report, a malformed/truncated report
  line, a non-object payload, a missing required field (`qt_version`,
  `platform`, `window_logical`, `window_dpr`, `grab`), a non-Wayland platform,
  an invalid logical window size (more than ±1 px from 640x480), or invalid
  `window_dpr`/`grab` values;
- Spectacle fails, times out, or does not create a non-empty screenshot;
- the probe window cannot be found in the screenshot, more than one candidate
  window matches the probe background (ambiguous), or the detected window's
  physical size differs from `640x480 × scale` by more than ±2 px;
- the sharpness analysis raises or returns incomplete, non-numeric or
  non-finite metrics (for example when the crop is too small for the default
  text region).

Non-fatal inconsistencies are reported as warnings instead: a `window_dpr`
that differs from the expected scale by more than 0.01, or a probe backing
store (`grab`) whose size differs from the Wayland buffer by more than 1 px.
Warnings are printed with a `warning:` prefix, recorded in the row, shown as
`warn` in the table status column, and do not change the exit code; failures
are printed with `FAIL:`, recorded in the row's `errors` list and in the
top-level `failures` list, and force a non-zero exit code.

The output scale is restored in a `finally` block after every run, including
when a case fails, an exception is raised, or the run is interrupted by
`SIGTERM`/`SIGHUP`/`SIGINT`. Restoration is verified by reading the scale back
with `kscreen-doctor`; a failed or mismatched restore is itself reported as a
failure.

Logs, full-screen screenshots and crops stay in the temporary work directory
whenever any case fails (and always with `--keep`); the path is printed at
the end (`artifacts kept in ...`). On a fully successful run without
`--keep`, the temporary directory is removed.

Exit codes: `0` all cases passed (warnings allowed), `1` one or more cases
failed or the run aborted with an internal error, `2` usage/precondition
error (unsupported Qt library, stale patched copy, output selection failure,
non-numeric / non-finite / non-positive scales, `--seconds` below 1, or a
negative / non-finite `--shot-delay`), `130` interrupted by SIGINT
(KeyboardInterrupt), `128+signal` terminated by SIGTERM/SIGHUP (143/129).
Usage errors are reported before any display setting is touched. `--json-out`
is written on failure too, with top-level `ok`, `failures`, `warnings` and
`restored_scale` fields next to the per-row `errors`/`warnings` lists.

The harness has automated regression tests in `tests/test_run_before_after.py`
(mocked probe, screenshot capture, `kscreen-doctor` and patcher gate; synthetic
Wayland traces, probe reports and screenshots; the host's Qt installation and
display configuration are never touched).

## Sharpness analysis

`analyze-sharpness.py` reproduces the metrics from `docs/ROOT_CAUSE_REPORT.md`.
It converts each image to luminance, crops it to the text region (default
`10,10,360,100`), and reports horizontal and vertical mean absolute gradient,
the number of fully bright pixels (luminance >= 200) and the number of
mid-grey pixels (luminance 30..199). Higher gradients and fewer mid-grey
pixels mean crisper edges; compare images whose crop has the same size.

```bash
python3 analyze-sharpness.py --crop 10,10,360,100 \
    shot-unpatched-content.png shot-patched-content.png native-075-reference.png

# machine-readable
python3 analyze-sharpness.py --json --crop 10,10,360,100 image.png
```

Inputs for the report's table: the composited unpatched window crop (480x361),
the composited patched window crop (480x361) and the QPainter 0.75 reference
image (480x360). The script requires Pillow and numpy and exits non-zero on
unreadable images or an out-of-bounds crop.

## Notes

- KWin does not expose `wlr-screencopy`, so `grim` fails; use Spectacle.
- At fractional scale the Qt buffer size is the indicator: equal to the logical
  destination means the client is not rendering at the fractional device scale.
