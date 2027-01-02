# Technical audit: KDE Scaling

**Audit date:** 2026-12-31 (documentation-only baseline)
**Updated:** 2027-01-02 (measurements and prototype results recorded)
**Target:** Fedora KDE Plasma 6 / KWin 6, Wayland; reference environment KWin 6.8.4 and Qt 6.12.1

The authoritative explanation of the root cause and its measurements is
`ROOT_CAUSE_REPORT.md`. This file records how the audit evolved: what was
hypothesised before measuring, what is now established, and what remains open.

## Earlier hypotheses (2026-12-31, not yet measured)

1. **Fractional scaling is a client/compositor contract.** `wp_fractional_scale_v1` communicates a preferred scale as an integer over 120; a client using it with `wp_viewporter` renders a buffer at that scale and sets a logical destination size. Application/toolkit buffer dimensions and compositor presentation had to be examined together.
2. **Qt warns that integer scales are simplest.** Qt 6.12 documents integer scale factors as preferred and warns that fractional scaling can produce artifacts. That was a reason to test Qt separately, not evidence of Qt's responsibility.
3. **75% needs special scrutiny.** Below 1.0 a compliant client renders fewer buffer pixels than logical surface pixels; whether that looks soft depended on the whole path.
4. **Sharpening is not a fix.** A global sharpening pass cannot restore detail that was never rendered.

## Findings supported by measurements

Measured on the reference machine (Fedora 45, KWin 6.8.4, Qt 6.12.1) at 0.75
output scale; full data, protocol traces and per-layer evidence are in
`ROOT_CAUSE_REPORT.md`.

- **Root cause:** Qt 6.12.1 clamps the `wp_fractional_scale_v1` preferred scale to `>= 1.0` in `QWaylandWindow::updateScale()`. Qt therefore renders 1 buffer pixel per logical pixel at 0.75 (e.g. 640x480 buffer for a 640x480 logical surface) and KWin shrinks the buffer 0.75x with `GL_LINEAR`.
- **KWin and the protocol are correct:** KWin advertises the fractional-scale protocol and `wp_viewporter`, sends `preferred_scale(90)` for 0.75, and rounds logical geometry to physical pixels.
- **GTK4 is correct:** `zenity` renders a 430x203 buffer for a 573x270 logical surface (0.75 native) and is crisp.
- **XWayland is sharp but stays at 100% size:** X11 windows render 1:1 physical and do not follow scales below 1.0.
- **The compositor runs on the Intel iGPU** (Mesa 26.3.2, OpenGL ES); the NVIDIA GPU is not in the desktop path, so it is not a blur source.
- **Font hinting is not the cause**; the same font renders crisp when rasterised at 0.75 and soft when downscaled from 1.0.

## Experimental prototype results

- A user-local patched copy of `libQt6WaylandClient` with the clamp branch NOPed makes Qt render native 0.75/0.8/0.9 buffers (480x360, 512x384, 576x432 for a 640x480 surface) while 1.0 and 1.25 stay unchanged; sharpness metrics improved and Qt Widgets / Qt Quick windows laid out correctly.
- The prototype is opt-in, never modifies system libraries, is pinned to the exact Fedora 45 `qt6-qtwayland 6.12.1-1.fc45.x86_64` build (SHA-256, build ID, SONAME, instruction sequence validated), and is described in `PROTOTYPE_QT_FRACTIONAL_SCALE_FIX.md`.
- A live before/after test (`tools/qtprobe/run-before-after.py`) verified on 2027-01-02 the buffer/destination change and improved sharpness metrics at 75/80/90% and unchanged behaviour at 100%; the measurements are in `PROTOTYPE_QT_FRACTIONAL_SCALE_FIX.md`. Repeat runs with the hardened harness reproduced the measurements exactly (8/8 cases passed, no warnings, scale restored and verified).
- The runtime harness now fails a case on probe failure/timeout, missing Wayland protocol events or probe JSON fields, buffer dimensions outside ±1 px of the expected scale (requested scale for patched runs, `max(scale, 1.0)` for unpatched runs), missing/ambiguous/invalidly sized probe windows, or screenshot/analysis failures; non-fatal anomalies are warnings. It preserves logs and screenshots on failure, restores and verifies the output scale on exceptions and interruptions, and returns non-zero on validation failures. Mocked regression tests are in `tests/test_run_before_after.py` (55 harness tests; 138 tests total, run on Python 3.11–3.13 in CI).
- Real-application validation on 2027-01-02 ran seven apps (KWrite, Kate, Dolphin, KCalc, Okular, Konsole, System Settings) at 0.75/0.80/0.90/1.00, unpatched and patched: all 56 runs passed, all 168 window states (startup plus two resizes) had buffers matching the expected scale (native fractional buffers patched, 1x clamped buffers unpatched below 100%, identical at 100%), geometry was preserved, and 100% rendering was unchanged. Details and unverified interactive surfaces are listed in `PROTOTYPE_QT_FRACTIONAL_SCALE_FIX.md`.

## Remaining uncertainties

- Only one output (eDP-1) and one KWin version (6.8.4) were tested; other connectors, mixed-DPI setups and other compositors are unverified.
- Qt states it does not support fractional scales below 100%; seven representative apps were checked for main-window layout, scaling and resizing at 0.75-1.00, but interactive surfaces (menus, dialogs, tooltips, popups, drag-and-drop), maximize/minimize/fullscreen, multi-window apps and custom OpenGL/video content remain unverified.
- No performance or frame-time benchmark was taken.
- The correct long-term fix is the source-level change in qtbase (upstream Qt or a Fedora patch); the binary patch is a test vehicle only.
- Other fractional scales above 100% were not part of this investigation; existing behaviour there is unchanged.

## Investigation plan (executed for the 75% case)

1. Captured output mode, scale, session, KWin/Qt versions and advertised protocols. Done.
2. Compared 75%, 80%, 90%, 100% (and 125% for the patched library). Done.
3. Compared Qt Widgets, Qt Quick, GTK4 (`zenity`) and XWayland (`kwrite` via `QT_QPA_PLATFORM=xcb`). Done.
4. Inspected `wp_fractional_scale_v1` events and buffer dimensions with `WAYLAND_DEBUG=1`. Done.
5. Attributed the artifacts to the client before proposing a patch. Done.

## First local data collection

Run `tools/collect-environment.sh` from this repository in the target Plasma Wayland session to reproduce the environment baseline. It only prints diagnostic information; it does not change display settings or capture screenshots.

## References

- [Qt 6.12 High DPI documentation](https://doc.qt.io/qt-6.12/highdpi.html)
- [Qt 6.12 scalability documentation](https://doc.qt.io/qt-6.12/scalability.html)
- [Wayland fractional-scale protocol](https://wayland.app/protocols/fractional-scale-v1)
- [KWin fractional-scale protocol support listing](https://wayland.app/protocols/fractional-scale-v1)
