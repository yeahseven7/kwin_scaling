# Technical audit: KDE Scaling

**Audit date:** 2026-12-31  
**Target:** Fedora KDE Plasma 6 / KWin 6, Wayland; initial reference environment is KWin 6.8.4 and Qt 6.12.1  
**Repository status at audit:** documentation-only baseline

## Findings

### 1. Fractional scaling is a client/compositor contract

The Wayland `wp_fractional_scale_v1` protocol communicates a preferred scale as an integer numerator over 120. A client that uses the protocol with `wp_viewporter` renders a buffer at the requested scale and sets a logical destination size; the surface buffer scale remains 1. This means application/toolkit buffer dimensions and compositor presentation must be examined together.

### 2. Qt's own documentation warns that integer scales are simplest

Qt 6.12 documents device-independent coordinates mapped to device pixels through the device-pixel ratio. It says integer scale factors are preferred and that 25% increments can also give good results, while warning that fractional scaling can produce visual artifacts in some applications. This is a reason to test Qt and non-Qt clients separately, not evidence that Qt alone is responsible.

### 3. A 75% setting needs special scrutiny

At a scale below 1.0, a client following the preferred fractional scale may render fewer buffer pixels than its logical surface dimensions. Whether that produces visible softness depends on the complete rendering path and the application's own rendering behavior. A global sharpening pass is not a root-cause fix and cannot restore detail that was never present in the source buffer.

## Investigation plan

1. Capture exact output mode, scale setting, session type, KWin/Qt versions, and advertised Wayland protocols.
2. Compare 75%, 80%, 90%, and 100% using the same applications, fonts, window sizes, and screenshot method.
3. Compare a Qt Widgets app, a Qt Quick app, a GTK app, and an XWayland app where available.
4. Inspect buffer dimensions and fractional-scale events for representative Wayland clients.
5. Attribute each artifact to client rendering, toolkit scale handling, KWin composition, or output presentation before proposing a patch.

## First local data collection

Run `tools/collect-environment.sh` from this repository in the target Plasma Wayland session. It only prints diagnostic information; it does not change display settings or capture screenshots.

## References

- [Qt 6.12 High DPI documentation](https://doc.qt.io/qt-6.12/highdpi.html)
- [Qt 6.12 scalability documentation](https://doc.qt.io/qt-6.12/scalability.html)
- [Wayland fractional-scale protocol](https://wayland.app/protocols/fractional-scale-v1)
- [KWin fractional-scale protocol support listing](https://wayland.app/protocols/fractional-scale-v1)
