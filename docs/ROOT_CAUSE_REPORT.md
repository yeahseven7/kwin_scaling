# Root-cause report: fractional scaling sharpness at 75%

**Measured:** 2027-01-01/02 on the reference machine
**Scope:** why text and UI are soft at 0.75 output scale, and which layers are already correct

All observations below were made on the live session with the display at 0.75
(`kscreen-doctor output.eDP-1.scale.0.75`, logical 2560x1440 on a 1920x1080 panel).
The setting was restored to 1.0 afterwards.

## Environment observed

| | |
|---|---|
| Stack | Fedora 45, Plasma 6.8.4, KWin 6.8.4-3.fc45, Qt 6.12.1, Qt Wayland 6.12.1, kernel 7.3.10 |
| Session | Wayland, KWin DRM backend, compositing type OpenGL ES |
| Output | eDP-1 (BOE) 1920x1080 @ 165 Hz, 344x194 mm, VRR always |
| Compositor renderer | Intel RPL-P iGPU, Mesa 26.3.2 (OpenGL ES 3.2), EGL |
| NVIDIA | RTX 5060, driver 620.85.02 open module, drives only the disconnected HDMI-A-2; not in the compositor or Xwayland GL path (Xwayland `glxinfo` also reports Intel) |
| Protocols | `wp_fractional_scale_manager_v1` v1, `wp_viewporter` v1, `wl_output` v4 (integer `scale` stays 1) |
| Xwayland | rootless, `[Xwayland] Scale` follows the output scale (`Workspace::updateXwaylandScale()` uses the max output scale while `[KScreen] XwaylandClientsScale` is true) |
| Fonts | Noto Sans 10 pt, XftAntialias=true, XftHintStyle=hintfull, XftSubPixel=rgb; no `QT_*` scale overrides |

## Result: one root cause, in the Qt Wayland client

KWin sends the correct fractional scale (90/120 = 0.75) to every surface. Qt 6.12.1
receives it and then clamps it to 1.0 in `QWaylandWindow::updateScale()`
(`src/plugins/platforms/wayland/qwaylandwindow.cpp` in qtbase):

```cpp
qreal preferredScale = mFractionalScale->preferredScale().value_or(1.0);
preferredScale = std::max<qreal>(1.0, preferredScale);
setScale(preferredScale);
```

Upstream Qt introduced this deliberately (commit 5043973b, *"client: Clamp fractional
scaling to be >= 1.0"*: *"Whilst the fractional scaling protocol supports values less
than 100%, Qt does not. In this case we should continue using 100% and let the
compositor take care of making it smaller."*). The clamp only exists because
`wl_surface.set_buffer_scale()` accepts integers >= 1; when `wp_viewporter` is in
use the clamp is not required. Chromium fixed the equivalent clamp in its
viewporter path (Chromium issue 438038776).

The consequence is measurable in the protocol trace at 75%:

| client | toolkit | logical surface | buffer | verdict |
|---|---|---|---|---|
| `kwrite` | Qt Widgets / Wayland | 640x480 | **640x480** (1.0x) | KWin downscales 0.75 |
| `systemsettings` | Qt Quick / Wayland | 931x657 | **931x657** (1.0x) | KWin downscales 0.75 |
| `qtprobe` (tools/qtprobe) | Qt Widgets / Wayland | 640x480 | **640x480** (1.0x) | KWin downscales 0.75 |
| `zenity` | GTK4 / Wayland | 573x270 | **430x203** (0.75x) | native, crisp |
| `kwrite` forced via `QT_QPA_PLATFORM=xcb` | Xwayland | 1920x1080 X screen | rendered 1:1 physical | sharp, but not shrunk (window stays 640 physical px) |

KWin then maps the 1x buffer onto 480x360 physical pixels with `GL_LINEAR`
(`BufferTextureOpenGL::createTexture` sets `GL_LINEAR`; no mipmaps are used).
Verified numerically: the composited 480x361 window matches a bilinear 0.75
resize of Qt's 640x481 `QWidget::grab()` with mean absolute difference 0.5/255.

## Sharpness measurement

`tools/qtprobe` draws a fixed text block and hairlines into a 640x480 logical
window. Text-region statistics (luminance, crop 10..360 x 10..100; a faint-text
metric where higher edge gradient and fewer mid-grey pixels mean crisper text),
reproduced by `tools/qtprobe/analyze-sharpness.py` (see its README). The live
before/after comparison at 75/80/90/100% is automated by
`tools/qtprobe/run-before-after.py`; the runtime results are recorded in
`PROTOTYPE_QT_FRACTIONAL_SCALE_FIX.md`.

| render path | mean abs gradient x | mean abs gradient y | fully bright pixels (>=200) | mid-grey (30..199) |
|---|---|---|---|---|
| unpatched Qt: KWin bilinear 0.75x of the 1x buffer | 8.47 | 7.17 | 243 | 3441 |
| patched Qt: native 0.75 buffer (see prototype doc) | 9.02 | 7.85 | 212 | 3080 |
| reference: same content rasterised at 0.75 via QPainter scale | 10.16 | 8.16 | 486 | 2405 |

The patched raster has steeper edges and fewer mid-grey pixels (less blending),
with slightly thinner strokes; the reference emulation uses a different
rasteriser path and is only a rough comparison target.

## Per investigation area

1. **Wayland fractional-scale protocol / buffer scaling** - correct. KWin advertises the protocol and sends `preferred_scale(90)`; the client decision is the problem.
2. **Qt device-pixel-ratio handling** - source of the softness: preferred scale clamped to >= 1.0.
3. **KWin compositor resampling / texture filtering** - works as designed; `GL_LINEAR` minification of a 1x buffer is what makes the clamp visible. Geometry is rounded to physical pixels (`ItemRendererOpenGL` rounds device bounds and logical positions), so fractional window offsets are not an additional blur source.
4. **Font rasterization and hinting** - not the primary cause: the same hinted font is crisp when rasterised at 0.75 and soft when downscaled from 1.0.
5. **Pixel alignment / fractional coordinates** - no issue found: KWin maps logical geometry to rounded device pixels.
6. **NVIDIA / Intel rendering paths** - the compositor and Xwayland GL run on Intel (Mesa 26.3.2); the NVIDIA GPU is not in the desktop path.
7. **XWayland vs native Wayland** - Xwayland apps render at native pixel size (sharp) but do not follow scales below 1.0; native Qt apps follow the scale but are resampled; GTK4 native apps are correct.
8. **Plasma panels, widgets, icons** - everything Qt-rendered (plasmashell, KDE apps, Plasma Quick) inherits the Qt clamp and the same 0.75 downscale.

## Summary

The blur is a client-side Qt clamp followed by a compositor bilinear downscale:
one source, not a stack of independent problems. Removing the clamp at the client
and letting Qt render its buffer at the 0.75 device scale removes the resample
entirely (see `PROTOTYPE_QT_FRACTIONAL_SCALE_FIX.md`).
