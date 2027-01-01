#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 KDE Scaling contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Create a patched user-local copy of Qt's libQt6WaylandClient.

Qt 6.12's QWaylandWindow::updateScale() contains

    preferredScale = std::max<qreal>(1.0, preferredScale);

so a client on an output with scale < 1.0 (e.g. 0.75) keeps rendering at
1 buffer pixel per logical pixel and leaves the downscale to the compositor.
The clamp is a leftover from wl_surface.set_buffer_scale(), which only
accepts integers >= 1; Qt always goes through wp_viewport when the
fractional-scale protocol is available, so the clamp is not needed there.

This script makes the compiled function return the preferred scale as-is.
It patches a COPY of the system library into a user directory; the system
package is never touched. The copy is only used when LD_LIBRARY_PATH
contains the destination directory (or if you wire that into your session
environment yourself).

The byte pattern is specific to Fedora 45 qt6-qtwayland 6.12.1-1.fc45
(x86_64). The script refuses to patch any other build.
"""

import argparse
import pathlib
import re
import shutil
import subprocess
import sys

SYMBOL = "_ZN15QtWaylandClient14QWaylandWindow11updateScaleEv"

# comisd %xmm0,%xmm1 ; ja +0x0a ; jmp setScale (the fell-through 1.0 branch)
CLAMP_PREFIX = bytes.fromhex("66 0f 2f c8 77 0a e9")
NOP5 = bytes.fromhex("0f 1f 44 00 00")


def find_library() -> pathlib.Path:
    out = subprocess.run(["ldconfig", "-p"], capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        if "libQt6WaylandClient.so.6 " in line and "x86-64" in line:
            return pathlib.Path(line.split("=>")[-1].strip()).resolve()
    sys.exit("libQt6WaylandClient.so.6 not found")


def text_section(lib: pathlib.Path):
    out = subprocess.run(["readelf", "-SW", str(lib)], capture_output=True, text=True, check=True).stdout
    m = re.search(r"\[\s*\d+\]\s+\.text\s+PROGBITS\s+([0-9a-f]+)\s+([0-9a-f]+)", out)
    if not m:
        sys.exit("could not locate .text")
    return int(m.group(1), 16), int(m.group(2), 16)


def symbol_address(lib: pathlib.Path) -> int:
    out = subprocess.run(["nm", "-D", "--defined-only", str(lib)], capture_output=True, text=True, check=True).stdout
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2].split("@")[0] == SYMBOL:
            return int(parts[0], 16)
    sys.exit(f"symbol {SYMBOL} not found")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dest", default=str(pathlib.Path.home() / ".local/lib/qt-fractional-scale-patch"),
                    help="directory for the patched library and its symlinks")
    ap.add_argument("--source", default=None, help="libQt6WaylandClient.so.6 to patch (default: system library)")
    args = ap.parse_args()

    src = pathlib.Path(args.source).resolve() if args.source else find_library()
    vaddr, offset = text_section(src)
    fn = symbol_address(src)
    file_off = offset + (fn - vaddr)

    data = bytearray(src.read_bytes())
    pos = data.find(CLAMP_PREFIX, file_off, file_off + 0x80)
    if pos == -1:
        sys.exit("clamp pattern not found in updateScale(); this Qt build is not supported")
    if data.find(CLAMP_PREFIX, pos + 1, file_off + 0x80) != -1:
        sys.exit("clamp pattern is ambiguous; refusing to patch")

    print(f"source: {src}")
    print(f"clamp at file offset {hex(pos)}: {data[pos:pos + 11].hex(' ')}")
    data[pos + 6:pos + 11] = NOP5
    print(f"patched bytes:            {data[pos:pos + 11].hex(' ')}")

    dest = pathlib.Path(args.dest).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / src.name
    target.write_bytes(data)
    target.chmod(0o755)
    link = dest / "libQt6WaylandClient.so.6"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(target.name)
    print(f"wrote:  {target}")
    print(f"        {link} -> {target.name}")


if __name__ == "__main__":
    main()
