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

## Notes

- KWin does not expose `wlr-screencopy`, so `grim` fails; use Spectacle.
- At fractional scale the Qt buffer size is the indicator: equal to the logical
  destination means the client is not rendering at the fractional device scale.
