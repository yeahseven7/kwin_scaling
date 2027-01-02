# KDE Scaling

KDE Scaling is an investigation and engineering project focused on improving text and UI clarity at fractional display scales, especially 75%, while preserving usable screen area.

The objective is not simply to apply a sharpening filter. The project will identify where softness or pixelation enters the rendering pipeline and prioritize correct rendering before considering post-processing.

## Problem statement

At fractional scale factors, the final image can be affected by several independent stages: toolkit layout and rasterization, client buffer scale and viewport handling, compositor transforms, output scaling, and application-specific rendering. A global sharpening pass cannot recover detail that was never rendered.

## Investigation priorities

- Establish repeatable visual tests at 75%, 80%, and 90%, with 100% as a reference.
- Separate text rendering issues from general UI/image resampling.
- Compare native Wayland clients, Qt applications, and XWayland applications.
- Trace fractional-scale protocol negotiation and buffer sizing.
- Determine whether artifacts originate in the application/toolkit, KWin, or output path.
- Evaluate any filtering or sharpening only as an optional final-stage experiment, with clear limits and a way to disable it.

## Technical direction

Start with measurement and source-level investigation of the actual Fedora KDE/KWin stack. Examine the relevant Wayland fractional-scale and viewport behavior, Qt's device-pixel-ratio handling, and KWin's output/compositing path. Do not assume that a compositor-side patch is the correct fix.

## Initial milestones

1. **Baseline capture** — record exact hardware, display mode, Plasma/KWin/Qt versions, scale settings, and representative screenshots.
2. **Reproduction matrix** — compare 75%, 80%, 90%, and 100% across selected Qt, native Wayland, and XWayland applications.
3. **Pipeline audit** — trace scale negotiation, buffer dimensions, transforms, and filtering in the relevant source.
4. **Root-cause report** — document which layer causes each reproducible artifact before changing code.
5. **Prototype and validation** — implement the narrowest justified fix and compare it objectively against the baseline.

## Current status

- `docs/ROOT_CAUSE_REPORT.md` — measurements from the target machine and the root cause: Qt 6.12 clamps the fractional scale to >= 1.0, so KWin bilinearly shrinks the 1x buffer at 75%; GTK4 and the KWin side are correct.
- `docs/PROTOTYPE_QT_FRACTIONAL_SCALE_FIX.md` — verified user-local prototype that removes the clamp (safety requirements, supported build, buffer sizes, scale sweep, real-application validation at 75/80/90/100%, limitations).
- `tools/patch-qt-wayland-fractional-scale.py` — validated helper that creates (or rolls back) the patched user-local library.
- `tools/qtprobe/` — reproducible Qt measurement probe, `analyze-sharpness.py` image analysis, and the hardened `run-before-after.py` runtime harness (validated measurements, failure handling, scale restoration, preserved diagnostics).
- `tests/` — 138 unit tests for the patcher, the sharpness analyzer and the runtime harness (synthetic ELF fixtures, images, traces and mocks; no host libraries or display settings are touched). CI runs them on Python 3.11, 3.12 and 3.13.

## Non-goals

- Do not trade legibility for smaller UI.
- Do not claim sharpening restores detail lost during scaling.
- Do not bundle this work into MorphGlass; the repositories and release paths remain independent.
