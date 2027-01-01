# Prototype: Qt Wayland fractional-scale fix for scales below 1.0

**Status:** verified prototype, not installed system-wide
**Target build:** Fedora 45 `qt6-qtwayland` 6.12.1-1.fc45 (x86_64)
**Related:** `ROOT_CAUSE_REPORT.md`

## What the fix is

Remove the `std::max<qreal>(1.0, preferredScale)` clamp in
`QWaylandWindow::updateScale()` so Qt renders its surface buffer at the scale
KWin publishes through `wp_fractional_scale_v1` (0.75 -> buffer = logical x 0.75).
Qt always pairs this with `wp_viewport.set_destination()`, which accepts any
destination size, so the integer `set_buffer_scale` restriction that the clamp
guarded against does not apply.

On the reference build the clamp compiles to this sequence inside
`QtWaylandClient::QWaylandWindow::updateScale()` in
`libQt6WaylandClient.so.6.12.1`:

```
66 0f 2f c8        comisd %xmm0,%xmm1      ; compare preferred scale with 1.0
77 0a              ja  +0x0a               ; preferred > 1.0 -> use preferred
e9 75 51 fa ff     jmp setScale            ; else fall through with xmm0 = 1.0 (the clamp)
```

The prototype replaces the 5-byte `jmp` with `0f 1f 44 00 00` (5-byte NOP) so both
paths reach the `movapd %xmm1,%xmm0; jmp setScale` tail and the preferred scale
is always used. Nothing else in the library is changed.

The patch does not touch the system package: a copy of the library is written to
`~/.local/lib/qt-fractional-scale-patch/` and is only loaded when
`LD_LIBRARY_PATH` points there (or after the user explicitly adopts it for the
session). `tools/patch-qt-wayland-fractional-scale.py` performs the copy, finds
the pattern via the exported symbol and refuses any build where the pattern is
missing or ambiguous.

Why a binary patch instead of a source build: this machine has no sudo access, no
Fedora source repositories and no Qt private headers (`qt6-qtbase-private-devel`
is not installed), so the one-instruction change was applied to a copy of the
packaged library to validate the approach. The proper form of the fix is the
one-line upstream source change in qtbase (or a distribution patch), which is the
recommended follow-up.

## How to reproduce

```bash
# 1. create the patched user-local library (system files untouched)
tools/patch-qt-wayland-fractional-scale.py

# 2. run any Qt app against it
LD_LIBRARY_PATH=~/.local/lib/qt-fractional-scale-patch kwrite

# 3. switch the display scale (reversible)
kscreen-doctor output.eDP-1.scale.0.75
kscreen-doctor output.eDP-1.scale.1
```

## Verification

Protocol traces (`WAYLAND_DEBUG=1`) at 0.75 before and after the patch:

| app | logical destination | buffer before | buffer after |
|---|---|---|---|
| `kwrite` (Qt Widgets) | 640x481 | 640x481 | **480x361** |
| `systemsettings` (Qt Quick) | 931x657 | 931x657 | **698x493** |
| `qtprobe` (Qt Widgets) | 640x480 | 640x481 | **480x360** |

Scale sweep with the patched library (kwrite, preferred scale from KWin in brackets):

| output scale | preferred scale | destination | buffer | ratio |
|---|---|---|---|---|
| 0.75 | 90 (0.75) | 640x480 | 480x360 | 0.75 |
| 0.80 | 96 (0.80) | 640x480 | 512x384 | 0.80 |
| 0.90 | 108 (0.90) | 640x480 | 576x432 | 0.90 |
| 1.00 | 120 (1.00) | 640x480 | 640x480 | 1.00 |
| 1.25 | 150 (1.25) | 739x364 | 924x455 | 1.25 |

Rendering check at 0.75 with the patched library:

- `qtprobe` composited output is now the native 0.75 raster: mean abs gradient
  9.02/7.85 (was 8.47/7.17), mid-grey pixels 3080 (was 3441); side-by-side crops
  show hinted, crisp strokes instead of the resampled soft edges.
- `kwrite` (Qt Widgets) and `systemsettings` (Qt Quick) open at the same window
  size as before, layout and controls render correctly, and text is sharp.
- Known-good behaviour at >= 1.0 is unchanged (the clamp is a no-op there).

## Limitations and risks

- Pinned to the exact library build. A `qt6-qtwayland` update replaces the system
  library; the user-local copy would then be stale and must be regenerated or
  removed. Do not leave it in place across Qt updates.
- Qt states it does not support fractional scales below 100%; only the inspected
  applications (Qt Widgets, Qt Quick, Plasma System Settings, KWrite) were checked
  for layout regressions at 0.75. Broader app testing is needed before any
  system-wide recommendation.
- Only one output (eDP-1) and one compositor (KWin 6.8.4) were tested.
- No performance regression measurement was taken; the change reduces the
  rendered pixel count (0.75^2 = 56% of the previous buffer area), so it should
  not increase GPU work.
- The proper long-term fix is the source-level change in qtbase (agreeing with
  the Chromium viewporter precedent), proposed upstream or carried as a Fedora
  patch. The binary patch here is a test vehicle, not a distribution artifact.
