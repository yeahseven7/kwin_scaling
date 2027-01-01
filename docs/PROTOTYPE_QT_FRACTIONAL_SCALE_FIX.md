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

## Limitations and risks

- Pinned to the exact library build; a `qt6-qtwayland` update makes the copy
  stale. The tool detects this (`--status` reports `stale`, install refuses)
  and must be rolled back and re-run after validating the new build.
- Qt states it does not support fractional scales below 100%; only the
  inspected applications (Qt Widgets, Qt Quick, Plasma System Settings, KWrite)
  were checked for layout regressions at 0.75. Broader app testing is needed
  before any system-wide recommendation.
- Only one output (eDP-1) and one compositor (KWin 6.8.4) were tested.
- No performance regression measurement was taken; the change reduces the
  rendered pixel count (0.75^2 = 56% of the previous buffer area), so it should
  not increase GPU work.
- The binary patch is an investigation vehicle, not a distribution artifact;
  the durable fix is the source-level change in qtbase.
