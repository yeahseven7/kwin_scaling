# Prototype: Qt Wayland fractional-scale fix for scales below 1.0

**Status:** verified, opt-in prototype; not installed system-wide
**Target build:** Fedora 45 `qt6-qtwayland-6.12.1-1.fc45.x86_64`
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
e9 75 51 fa ff     jmp setScale@plt        ; else fall through with xmm0 = 1.0 (the clamp)
```

The prototype replaces the 5-byte `jmp` with `0f 1f 44 00 00` (5-byte NOP) so both
paths reach the `movapd %xmm1,%xmm0; jmp setScale` tail and the preferred scale
is always used. Nothing else in the library is changed, and the patch never
changes the file size.

The proper form of the fix is the one-line source change in qtbase (or a
distribution patch). The binary patch is the test vehicle used because the
reference machine has no sudo, no Fedora source repositories and no Qt private
headers (`qt6-qtbase-private-devel` is not installed).

## Supported build (explicitly pinned)

The tool refuses every other build. The values below were read from the
installed library and package on the reference machine; they are not inferred.

| | |
|---|---|
| Package | `qt6-qtwayland-6.12.1-1.fc45.x86_64` |
| Library | `libQt6WaylandClient.so.6.12.1` |
| SONAME | `libQt6WaylandClient.so.6` |
| SHA-256 | `9d773c8733502defba585d5be7d298962131a8f8b21ed92ce99ee0dea5a1c67d` |
| GNU build ID | `7521a713a3a6d0d686b6e8fb5584304d29af34d2` |
| Symbol | `_ZN15QtWaylandClient14QWaylandWindow11updateScaleEv`, 0x127 bytes |
| Clamp offset in function | 0x20 (`comisd`), patched jmp at 0x26 |

When Qt is updated, the new library will not match this table and the tool
refuses it. A user-local copy built from an older library is reported as stale.

## Safety requirements enforced by the patcher

`tools/patch-qt-wayland-fractional-scale.py` validates before it copies or
writes anything, and every failure exits non-zero without touching the
destination:

- **File / ELF format:** must be an ELF64 little-endian shared object (`ET_DYN`).
- **Architecture:** must be `EM_X86_64`.
- **SONAME:** must be `libQt6WaylandClient.so.6`.
- **Build identity:** SHA-256 must match an explicitly supported build, and the
  GNU build ID must match that build.
- **Package version:** the installed `qt6-qtwayland` rpm version must equal the
  supported build's version (when `rpm` is available).
- **Symbol location:** `QWaylandWindow::updateScale` must be a function symbol
  in `.dynsym` with the expected size; the patch offset is derived from its
  address, not from a file-wide byte search.
- **Instruction sequence:** the complete sequence around the clamp (prologue
  through both `1.0` constant loads, the `comisd`/`ja`, the `jmp` pair, the
  `movapd` and the NOP padding) is verified, including that the RIP-relative
  constants really hold `1.0` and that all three jumps target the same
  `setScale` PLT stub (resolved through `.rela.plt` and `.plt.sec`).
- **Unique match:** the clamp opcode pattern must occur exactly once inside
  the function and at the expected offset; missing, duplicated or shifted
  patterns are rejected.
- **System files are never written:** a destination under `/usr`, `/lib`,
  `/lib64`, `/bin`, `/sbin`, `/etc` or `/boot` is refused; the source library
  is only read, and the patched copy is always a user-local file.
- **Existing copies are preserved:** the destination must be absent, empty or
  a verified copy of the same library. A directory with files but no valid
  manifest is refused; a copy whose manifest does not match the current
  library is reported as stale and requires an explicit `--rollback`.
- **Verified write:** the patched bytes are re-read from disk and re-verified
  (patch bytes in place, surrounding instructions intact, SHA-256 matches the
  expected patched digest) before the temporary file is atomically renamed
  into place; a manifest records source and patched hashes.
- **Trusted manifest and fail-closed rollback:** the manifest is validated
  strictly (JSON object, schema 1, required fields and types, 64-hex hashes,
  build ID, plain library file name). Malformed, symlinked or mismatched
  manifests are treated as corrupt state; `--rollback` refuses system
  directories, path traversal, absolute or nested file names and symlinked
  targets. Every file it removes is a direct child proven by the manifest hash
  or, for legacy copies without a manifest, by the known patched SHA-256 of a
  supported build; unrelated files are preserved.
- **Stale detection and rollback:** `--status` reports unsupported builds,
  staleness and corruption; `--rollback` removes only the files this tool
  created (including legacy copies without a manifest) and leaves the system
  library untouched.

## Usage

```bash
# show state (library/build identity, supported?, patched copy state)
tools/patch-qt-wayland-fractional-scale.py --status

# create the patched user-local copy (default: ~/.local/lib/qt-fractional-scale-patch)
tools/patch-qt-wayland-fractional-scale.py

# run any Qt app against it
LD_LIBRARY_PATH=~/.local/lib/qt-fractional-scale-patch kwrite

# switch the display scale (reversible)
kscreen-doctor output.eDP-1.scale.0.75
kscreen-doctor output.eDP-1.scale.1

# remove the patched copy (system library was never modified)
tools/patch-qt-wayland-fractional-scale.py --rollback
```

## Tests

`tests/test_patch_qt_wayland_fractional_scale.py` exercises the validator and the
installer with synthetic ELF64 fixtures from `tests/elf_fixture.py`; it never
opens the host's Qt library. Covered cases: valid fixture accepted; unknown
build, wrong architecture, non-shared object, wrong SONAME, missing / duplicated
/ shifted clamp pattern, modified `ja` / `movapd` / default-path sequence,
non-1.0 constant, disagreeing jump targets, wrong PLT stub, symbol-size, build-ID
and rpm-version mismatches; patch-only-changes-the-jmp; corrupted patch
verification; install, idempotent re-install, pre-existing destination refused,
failed verification blocks the write, system destination refused, stale/corrupt
state detection, rollback (including legacy directories) and CLI rollback.

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

`tests/test_analyze_sharpness.py` covers `tools/qtprobe/analyze-sharpness.py`
with synthetic images.

`tests/test_run_before_after.py` covers the runtime harness with mocks and
synthetic fixtures (fake probe processes, Wayland traces, probe JSON reports,
screenshots, and `kscreen-doctor`/patcher stubs; the host's Qt installation
and display configuration are never touched). Covered cases: failed, timed-out
and unstartable probe execution; missing Wayland protocol events;
preferred-scale mismatch; invalid buffer dimensions (including rounding
tolerance and the expected unpatched 1x clamp); missing, unreadable,
ambiguous and wrongly sized probe windows; missing screenshots and invalid
screenshot crops; sharpness analysis failures (including invalid or
non-finite metric values); truncated, incomplete, non-object and non-Wayland
JSON reports (including non-finite DPR values); warnings that do not fail a
case; scale restoration after failed cases, exceptions, `KeyboardInterrupt`
and signal exits; restore verification failure; artifact preservation on
failure; and exit codes 0/1/2/130 (plus 128+signal for SIGTERM/SIGHUP).

The suite has 138 tests (83 for the patcher and sharpness analyzer, 55 for the
runtime harness) and runs on Python 3.11, 3.12 and 3.13 in CI.

## Verification (measured on the reference machine)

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
  show hinted, crisp strokes instead of the resampled soft edges. The numbers
  can be reproduced with `tools/qtprobe/analyze-sharpness.py` (see
  `tools/qtprobe/README.md`).
- `kwrite` (Qt Widgets) and `systemsettings` (Qt Quick) open at the same window
  size as before, layout and controls render correctly, and text is sharp.
- Known-good behaviour at >= 1.0 is unchanged (the clamp is a no-op there).

## Runtime before/after test (2027-01-02)

Automated with `tools/qtprobe/run-before-after.py` on the live KWin Wayland
session. Environment: Fedora 45, Plasma/KWin 6.8.4, Qt 6.12.1, Wayland
platform plugin, eDP-1 1920x1080, Intel iGPU (Mesa). The system library was
validated against the pinned build (`sha256 9d773c87...1a67d`, build ID
`7521a713...34d2`, `qt6-qtwayland-6.12.1-1.fc45.x86_64`); the patched library
(`sha256 c63712ad...518a`) was loaded via `LD_LIBRARY_PATH` only. Rollback was
verified (`--rollback` then reinstall) before the run; the original 100% scale
was restored afterwards.

The hardened harness (see `tools/qtprobe/README.md`) reproduced this table
exactly on repeat runs: all 8 cases passed with no warnings, exit code 0, and
the output scale was restored and verified at 1.00. The hardened harness now
rejects a case on probe failure/timeout, missing protocol
events or JSON fields, buffer dimensions outside ±1 px of the expected scale
(requested scale for patched runs, `max(scale, 1.0)` for unpatched runs),
missing/ambiguous/invalidly sized probe windows, or screenshot/analysis
failures; non-fatal anomalies are reported as warnings. Logs and screenshots
are preserved when a case fails, and every scale change is restored and
verified even on exceptions or interruption.

Each cell is `unpatched -> patched`. "buffer" is the Wayland buffer created by
the Qt probe; `window_dpr` is the devicePixelRatio Qt reports for the window
(`QScreen` keeps DPR 1, fractional scale comes through
`wp_fractional_scale_v1`). Sharpness is measured on the composited screenshot
crop (10,10)-(360,100) with `tools/qtprobe/analyze-sharpness.py`.

| output scale | preferred scale | destination | buffer | window DPR | grad_x | grad_y | bright (>=200) | mid-grey (30..199) |
|---|---|---|---|---|---|---|---|---|
| 0.75 | 0.75 | 640x481 | 640x481 -> **480x361** | 1 -> **0.75** | 8.47 -> **9.02** | 7.17 -> **7.85** | 243 -> 212 | 3441 -> **3080** |
| 0.80 | 0.80 | 640x480 | 640x480 -> **512x384** | 1 -> **0.80** | 9.82 -> **10.66** | 7.86 -> **8.24** | 425 -> 372 | 3615 -> **3354** |
| 0.90 | 0.90 | 640x480 | 640x480 -> **576x432** | 1 -> **0.90** | 11.32 -> **13.38** | 9.10 -> **10.56** | 407 -> 869 | 4725 -> **3645** |
| 1.00 | 1.00 | 640x480 | 640x480 -> 640x480 | 1 -> 1 | 16.81 -> 16.81 | 13.36 -> 13.36 | 1610 -> 1610 | 3289 -> 3289 |

Interpretation: with the patched library the buffer matches the fractional
output scale at 0.75/0.80/0.90 (previously always 1x logical, so KWin had to
shrink it), the edge gradients rise and mid-grey blending drops at every
sub-100% scale, and 100% behaviour is byte-identical. This confirms the
1x-buffer/downscaling cause and the fix: **verified at 75, 80 and 90%;
unchanged at 100%.** Kit: Qt Widgets probe; Qt Quick and KWrite were checked
separately at 75% only (buffer sizes above).

## Real-application validation (2027-01-02)

Scope: check that the user-local patched library (`LD_LIBRARY_PATH` override
only; the system library was not modified) behaves correctly outside the
custom probe. Seven representative Qt applications were run on the same
reference session (Fedora 45, Plasma/KWin 6.8.4, Qt 6.12.1, eDP-1 1920x1080,
Intel iGPU) at 0.75, 0.80, 0.90 and 1.00, each once with the system library
(unpatched) and once with the patched copy:

| Application | Toolkit / rendering path | Exercised |
|---|---|---|
| KWrite | Qt Widgets, KTextEditor | welcome page, menus, toolbar icons, recent-documents list |
| Kate | Qt Widgets, KTextEditor/KParts | welcome page, tab bar, toolbar, sidebar, bottom panel |
| Dolphin | Qt Widgets, KIO/KItemViews | places sidebar, icon view with folder icons, toolbar, status bar |
| KCalc | Qt Widgets | compact button grid, display, menus |
| Okular | Qt Widgets, KParts shell | welcome page, toolbar icons, recent-documents area |
| Konsole | Qt Widgets, terminal rendering | prompt text, block cursor, tab bar, toolbar |
| System Settings | Qt Quick / Kirigami (scene graph) | Quick Settings page, sidebar icons, toggles, sliders, thumbnails |

Method: each app was launched with `WAYLAND_DEBUG=1` (plus the user-local
patched library via `LD_LIBRARY_PATH` for patched runs), waited for its window
to appear, resized twice with `kdotool` (900x650 then 680x500 logical frame),
and screenshotted with Spectacle after startup and after the final resize.
For each of the 56 app/scale/mode runs the Wayland trace was checked for
`preferred_scale`, `wp_viewport.set_destination` and matching `wl_buffer`
sizes, and the KWin window frame geometry was compared with the client
destination.

Verified results (56/56 runs, 168 window states):

- `preferred_scale` was present in every run and matched the output scale
  (90/96/108/120).
- In every unpatched run at 0.75/0.80/0.90 the main-window buffer stayed at
  1x the logical destination (for example 672x466 buffer for a 672x466
  destination at 0.75); at 1.00 both modes used 672x466.
- In every patched run the buffer matched destination x scale within 1 px
  rounding, at startup and after both resizes. At the forced 680x500 frame
  (672x466 client destination): 0.75 -> 504x350, 0.80 -> 538x373,
  0.90 -> 605x419, 1.00 -> 672x466. All seven apps, including Qt Quick
  System Settings, showed the same behaviour.
- Window geometry was preserved: destination dimensions stayed consistent
  with the KWin frame (8 px width and 34-35 px height of decorations) at
  every scale and after both resizes; no wrong scaling or clipping was
  observed.
- Visual inspection of side-by-side crops at 0.75 (all seven apps), 0.80
  (KWrite, System Settings) and 0.90 (KWrite, System Settings) shows crisper
  text and intact thin lines, icons and controls with unchanged layout.
- 100% rendering: comparing the interior of the final resized window between
  unpatched and patched runs, KWrite, Kate, KCalc, Okular and Konsole were
  pixel-identical (0 differing pixels). Dolphin differed only in a sidebar
  hover highlight (the mouse pointer landed on a different item because the
  restored window position differed) and System Settings only in an 18-pixel
  blinking text caret in the search field; no rendering differences were
  found. Buffer sizes at 100% were identical in both modes.
- One initial Kate batch produced empty `WAYLAND_DEBUG` logs; the trace
  validation rejected those runs as incomplete, and a clean re-run produced
  complete traces and passed all eight Kate cases.

Not verified / requires manual validation:

- Interactive surfaces: menus, context menus, tooltips, dialogs, popups,
  drag-and-drop, file open/save flows and multi-window applications were not
  exercised. Only the main window of each app was traced and screenshotted.
- Maximize/minimize/fullscreen/restore and tiling were not tested; resizing
  was done programmatically with `kdotool` at two fixed sizes.
- Applications with custom OpenGL/video/canvas content (for example Gwenview
  image viewing, Okular with a rendered PDF, System Settings subpages with
  animated or WebEngine content) were not tested beyond their start pages.
- Only one output (eDP-1), one compositor (KWin 6.8.4) and one Qt build
  (6.12.1) were tested; multi-monitor, mixed-DPI, other connectors and other
  compositors remain untested.
- No performance or frame-time measurement was taken during app runs.

## Limitations and risks

- Pinned to the exact library build; a `qt6-qtwayland` update makes the copy
  stale. The tool detects this (`--status` reports `stale`, install refuses)
  and must be rolled back and re-run after validating the new build.
- Qt states it does not support fractional scales below 100%; seven
  representative applications (six Qt Widgets apps and Qt Quick System
  Settings) were checked at 0.75-1.00 for main-window layout, scaling and
  regressions (see "Real-application validation" above), but interactive
  surfaces (menus, dialogs, tooltips, popups, drag-and-drop) and applications
  with custom OpenGL/video/canvas content remain unverified. Broader manual
  testing is needed before any system-wide recommendation.
- Only one output (eDP-1) and one compositor (KWin 6.8.4) were tested.
- No performance regression measurement was taken; the change reduces the
  rendered pixel count (0.75^2 = 56% of the previous buffer area), so it should
  not increase GPU work.
- The binary patch is an investigation vehicle, not a distribution artifact;
  the durable fix is the source-level change in qtbase.
