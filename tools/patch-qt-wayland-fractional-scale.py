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

This tool validates the installed library against an explicitly supported
build (SHA-256, build ID, SONAME, Qt package version, symbol location and the
complete instruction sequence around the clamp) and writes a PATCHED COPY to
a user directory. The system package is never modified. The copy is only
used when LD_LIBRARY_PATH contains the destination directory.

Usage:
    patch-qt-wayland-fractional-scale.py                # install user-local copy
    patch-qt-wayland-fractional-scale.py --status       # show current state
    patch-qt-wayland-fractional-scale.py --rollback     # remove the copy

Exit codes: 0 = success/nothing to do, 2 = validation or state error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import stat
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Sequence

# --------------------------------------------------------------------------
# Supported builds (explicitly pinned - never guess or auto-accept others)
# --------------------------------------------------------------------------

UPDATE_SCALE_SYMBOL = "_ZN15QtWaylandClient14QWaylandWindow11updateScaleEv"
SET_SCALE_SYMBOL = "_ZN15QtWaylandClient14QWaylandWindow8setScaleEd"
EXPECTED_SONAME = "libQt6WaylandClient.so.6"


@dataclass(frozen=True)
class SupportedBuild:
    name: str
    rpm_name: str
    rpm_version: str  # version-release.arch as printed by rpm
    soname: str
    sha256: str
    build_id: str
    function: str
    function_size: int
    clamp_offset: int  # offset of the comisd inside the function
    patch_offset: int  # offset of the 5-byte jmp replaced by NOP5
    library_filename: str  # expected file name of the patched library
    patched_sha256: str  # SHA-256 of the patched library


SUPPORTED_BUILDS: tuple[SupportedBuild, ...] = (
    SupportedBuild(
        name="Fedora 45 qt6-qtwayland-6.12.1-1.fc45.x86_64",
        rpm_name="qt6-qtwayland",
        rpm_version="6.12.1-1.fc45.x86_64",
        soname=EXPECTED_SONAME,
        sha256="9d773c8733502defba585d5be7d298962131a8f8b21ed92ce99ee0dea5a1c67d",
        build_id="7521a713a3a6d0d686b6e8fb5584304d29af34d2",
        function=UPDATE_SCALE_SYMBOL,
        function_size=0x127,
        clamp_offset=0x20,
        patch_offset=0x26,
        library_filename="libQt6WaylandClient.so.6.12.1",
        patched_sha256="c63712ad8b97f61018229f05be54c171291bee127efbe4ee19dd90ba73e7518a",
    ),
)

# Instruction template of the clamp sequence (relative targets are validated
# separately, so only the fixed bytes are spelled out here).
#
#   0x00  f3 0f 1e fa             endbr64
#   0x04  48 8b 47 40             mov 0x40(%rdi),%rax        ; mFractionalScale
#   0x08  48 85 c0                test %rax,%rax
#   0x0b  74 43                   je +0x43
#   0x0d  80 78 28 00             cmpb $0x0,0x28(%rax)
#   0x11  74 2d                   je +0x2d
#   0x13  f2 0f 10 48 20          movsd 0x20(%rax),%xmm1     ; preferredScale
#   0x18  f2 0f 10 05 <disp32>    movsd const,%xmm0          ; const == 1.0
#   0x20  66 0f 2f c8             comisd %xmm0,%xmm1
#   0x24  77 0a                   ja +0x0a                   ; -> movapd path
#   0x26  e9 <rel32>              jmp setScale@plt           ; clamp: uses 1.0
#   0x2b  0f 1f 44 00 00          nopl
#   0x30  66 0f 28 c1             movapd %xmm1,%xmm0         ; use preferred
#   0x34  e9 <rel32>              jmp setScale@plt
#   0x39  0f 1f 80 00 00 00 00    nopl
#   0x40  f2 0f 10 05 <disp32>    movsd const,%xmm0          ; default 1.0 path
#   0x48  e9 <rel32>              jmp setScale@plt
#   0x4d  0f 1f 00                nopl
SEQUENCE_LEN = 0x50
FIXED_HEAD = bytes.fromhex(
    "f30f1efa"  # endbr64
    "488b4740"  # mov 0x40(%rdi),%rax
    "4885c0"    # test %rax,%rax
    "7443"      # je +0x43
    "80782800"  # cmpb $0x0,0x28(%rax)
    "742d"      # je +0x2d
    "f20f104820"  # movsd 0x20(%rax),%xmm1
    "f20f1005"  # movsd <rip>,%xmm0
)
FIXED_CLAMP_PREFIX = bytes.fromhex("660f2fc8770ae9")  # comisd; ja +0x0a; jmp rel32
FIXED_AFTER_CLAMP = bytes.fromhex(
    "0f1f440000"  # nopl
    "660f28c1"  # movapd %xmm1,%xmm0
    "e9"  # jmp rel32
)
FIXED_AFTER_JMP = bytes.fromhex("0f1f8000000000" "f20f1005")  # nopl; movsd <rip>
NOP5 = bytes.fromhex("0f1f440000")
PATCHED_CLAMP_PREFIX = bytes.fromhex("660f2fc8770a") + NOP5  # 11 bytes
CLAMP_OPCODE = bytes.fromhex("660f2fc8770ae9")


class ValidationError(Exception):
    """The file is not a supported, patchable Qt Wayland library."""


class StateError(Exception):
    """The destination directory has an unexpected or stale state."""


# --------------------------------------------------------------------------
# Minimal ELF64 reader (stdlib only, no external tools required)
# --------------------------------------------------------------------------

ET_DYN = 3
EM_X86_64 = 62
PT_LOAD = 1
DT_SONAME = 14
SHT_NOBITS = 8
STT_FUNC = 2


class Elf64:
    def __init__(self, data: bytes, label: str = "file"):
        self.label = label
        self.data = data
        if len(data) < 64 or data[:4] != b"\x7fELF":
            raise ValidationError(f"{label}: not an ELF file")
        if data[4] != 2:
            raise ValidationError(f"{label}: not a 64-bit ELF (EI_CLASS={data[4]})")
        if data[5] != 1:
            raise ValidationError(f"{label}: not a little-endian ELF (EI_DATA={data[5]})")
        if data[6] != 1:
            raise ValidationError(f"{label}: unexpected ELF version {data[6]}")
        try:
            (self.e_type, self.e_machine, self.e_version, self.e_entry, self.e_phoff,
             self.e_shoff, self.e_flags, self.e_ehsize, self.e_phentsize,
             self.e_phnum, self.e_shentsize, self.e_shnum, self.e_shstrndx) = \
                struct.unpack_from("<HHIQQQIHHHHHH", data, 16)
        except struct.error as exc:
            raise ValidationError(f"{label}: truncated ELF header") from exc
        self.sections = self._read_sections()
        self.segments = self._read_segments()

    def _read_sections(self) -> list[dict]:
        d = self.data
        if self.e_shoff == 0 or self.e_shnum == 0:
            raise ValidationError(f"{self.label}: ELF has no section headers")
        if self.e_shentsize < 64:
            raise ValidationError(f"{self.label}: invalid section header size")
        if self.e_shoff + self.e_shnum * self.e_shentsize > len(d):
            raise ValidationError(f"{self.label}: section headers out of range")
        raw = []
        for i in range(self.e_shnum):
            off = self.e_shoff + i * self.e_shentsize
            f = struct.unpack_from("<IIQQQQIIQQ", d, off)
            raw.append({"index": i, "name_off": f[0], "type": f[1], "flags": f[2],
                        "addr": f[3], "offset": f[4], "size": f[5], "link": f[6],
                        "info": f[7], "align": f[8], "entsize": f[9]})
        for s in raw:
            if s["type"] != SHT_NOBITS and (s["offset"] > len(d) or s["size"] > len(d) - s["offset"]):
                raise ValidationError(
                    f"{self.label}: section {s['index']} extends beyond end of file")
        if self.e_shstrndx >= len(raw):
            raise ValidationError(f"{self.label}: invalid section string table index")
        strtab = raw[self.e_shstrndx]
        for s in raw:
            s["name"] = self._cstring(strtab["offset"] + s["name_off"], strtab["offset"], strtab["size"])
        return raw

    def _read_segments(self) -> list[dict]:
        d = self.data
        segs = []
        if self.e_phoff and self.e_phnum:
            if self.e_phentsize < 56 or self.e_phoff + self.e_phnum * self.e_phentsize > len(d):
                raise ValidationError(f"{self.label}: program headers out of range")
            for i in range(self.e_phnum):
                off = self.e_phoff + i * self.e_phentsize
                f = struct.unpack_from("<IIQQQQQQ", d, off)
                if f[5] and (f[2] > len(d) or f[5] > len(d) - f[2]):
                    raise ValidationError(
                        f"{self.label}: program header {i} extends beyond end of file")
                segs.append({"type": f[0], "flags": f[1], "offset": f[2], "vaddr": f[3],
                             "filesz": f[5], "memsz": f[6]})
        return segs

    def _cstring(self, offset: int, limit_start: int, limit_size: int) -> str:
        d = self.data
        limit_end = limit_start + limit_size
        if limit_size <= 0 or limit_start < 0 or limit_end > len(d):
            raise ValidationError(f"{self.label}: string table range out of bounds")
        if offset < limit_start or offset >= limit_end:
            raise ValidationError(f"{self.label}: string offset out of range")
        end = d.find(b"\x00", offset, limit_end)
        if end == -1:
            raise ValidationError(f"{self.label}: unterminated string in string table")
        return d[offset:end].decode("utf-8", "replace")

    def section(self, name: str) -> dict:
        for s in self.sections:
            if s["name"] == name:
                return s
        raise ValidationError(f"{self.label}: missing section {name}")

    def has_section(self, name: str) -> bool:
        return any(s["name"] == name for s in self.sections)

    def vaddr_to_offset(self, vaddr: int) -> int:
        for seg in self.segments:
            if seg["type"] == PT_LOAD and seg["vaddr"] <= vaddr < seg["vaddr"] + seg["filesz"]:
                off = seg["offset"] + (vaddr - seg["vaddr"])
                if off < len(self.data):
                    return off
        for s in self.sections:
            if s["addr"] <= vaddr < s["addr"] + s["size"] and s["size"]:
                off = s["offset"] + (vaddr - s["addr"])
                if off < len(self.data):
                    return off
        raise ValidationError(f"{self.label}: virtual address {vaddr:#x} is not file-backed")

    def double_at(self, vaddr: int) -> float:
        off = self.vaddr_to_offset(vaddr)
        if off + 8 > len(self.data):
            raise ValidationError(f"{self.label}: constant at {vaddr:#x} out of range")
        return struct.unpack_from("<d", self.data, off)[0]

    def soname(self) -> str:
        dyn = self.section(".dynamic")
        dynstr = self.section(".dynstr")
        entsize = dyn["entsize"] or 16
        if entsize < 16 or dyn["size"] % entsize:
            raise ValidationError(f"{self.label}: malformed .dynamic section size")
        entries = []
        for off in range(dyn["offset"], dyn["offset"] + dyn["size"], entsize):
            tag, val = struct.unpack_from("<qQ", self.data, off)
            if tag == 0:
                break
            if tag == DT_SONAME:
                entries.append(val)
        if len(entries) != 1:
            raise ValidationError(f"{self.label}: expected exactly one DT_SONAME, found {len(entries)}")
        return self._cstring(dynstr["offset"] + entries[0], dynstr["offset"], dynstr["size"])

    def build_id(self) -> str:
        sec = self.section(".note.gnu.build-id")
        d = self.data
        off = sec["offset"]
        end = off + sec["size"]
        while off + 12 <= end:
            namesz, descsz, ntype = struct.unpack_from("<III", d, off)
            name_off = off + 12
            padded_names = (namesz + 3) & ~3
            desc_off = name_off + padded_names
            padded_desc = (descsz + 3) & ~3
            next_off = desc_off + padded_desc
            if padded_names < namesz or padded_desc < descsz or next_off > end:
                raise ValidationError(f"{self.label}: malformed build ID note")
            name = d[name_off:name_off + namesz].rstrip(b"\x00")
            if ntype == 3 and name == b"GNU":
                return d[desc_off:desc_off + descsz].hex()
            off = next_off
        raise ValidationError(f"{self.label}: no GNU build ID note found")

    def dynamic_symbols(self) -> dict[str, tuple[int, int, int]]:
        """Return {name: (value, size, info)} for defined/undefined entries."""
        sym = self.section(".dynsym")
        strtab = self.section(".dynstr")
        entsize = sym["entsize"] or 24
        if entsize < 24 or sym["size"] % entsize:
            raise ValidationError(f"{self.label}: invalid .dynsym entry size")
        out: dict[str, tuple[int, int, int]] = {}
        for off in range(sym["offset"], sym["offset"] + sym["size"], entsize):
            st_name, st_info, _st_other, _st_shndx, st_value, st_size = \
                struct.unpack_from("<IBBHQQ", self.data, off)
            if st_name == 0:
                continue
            name = self._cstring(strtab["offset"] + st_name, strtab["offset"], strtab["size"])
            out.setdefault(name.split("@", 1)[0], (st_value, st_size, st_info))
        return out

    def plt_stub_for(self, symbol: str) -> int | None:
        """Address of the PLT stub for a JUMP_SLOT symbol, if there is one."""
        if not self.has_section(".rela.plt"):
            return None
        rela = self.section(".rela.plt")
        sym = self.section(".dynsym")
        strtab = self.section(".dynstr")
        entsize = rela["entsize"] or 24
        sym_entsize = sym["entsize"] or 24
        if entsize < 24 or rela["size"] % entsize:
            raise ValidationError(f"{self.label}: invalid .rela.plt entry size")
        if sym_entsize < 24 or sym["size"] % sym_entsize:
            raise ValidationError(f"{self.label}: invalid .dynsym entry size")
        n_syms = sym["size"] // sym_entsize
        plt = None
        for name in (".plt.sec", ".plt"):
            if self.has_section(name):
                plt = self.section(name)
                break
        if plt is None:
            return None
        index = 0
        for off in range(rela["offset"], rela["offset"] + rela["size"], entsize):
            _r_offset, r_info, _r_addend = struct.unpack_from("<QQq", self.data, off)
            sym_idx = r_info >> 32
            if sym_idx >= n_syms:
                raise ValidationError(
                    f"{self.label}: relocation references out-of-range symbol index {sym_idx}")
            sym_off = sym["offset"] + sym_idx * sym_entsize
            st_name = struct.unpack_from("<I", self.data, sym_off)[0]
            nm = self._cstring(strtab["offset"] + st_name, strtab["offset"], strtab["size"])
            if nm.split("@", 1)[0] == symbol:
                return plt["addr"] + 16 * (index if plt["name"] == ".plt.sec" else index + 1)
            index += 1
        return None


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PatchPlan:
    build: SupportedBuild
    source_sha256: str
    function_vaddr: int
    function_offset: int  # file offset of the function
    patch_file_offset: int  # file offset of the 5-byte jmp to replace


def _read_i32(data: bytes, off: int) -> int:
    return struct.unpack_from("<i", data, off)[0]


def _validate_sequence(elf: Elf64, fn_vaddr: int, fn_off: int, build: SupportedBuild) -> None:
    data = elf.data
    seq = data[fn_off:fn_off + SEQUENCE_LEN]
    if len(seq) < SEQUENCE_LEN:
        raise ValidationError("updateScale() is shorter than the expected clamp sequence")
    limit = fn_off + build.function_size
    matches = []
    start = fn_off
    while True:
        pos = data.find(CLAMP_OPCODE, start, limit)
        if pos == -1:
            break
        matches.append(pos - fn_off)
        start = pos + 1
    if len(matches) != 1:
        raise ValidationError(
            f"expected exactly one clamp pattern in updateScale(), found {len(matches)}"
            + (f" at offsets {[hex(m) for m in matches]}" if matches else ""))
    if matches[0] != build.clamp_offset:
        raise ValidationError(
            f"clamp pattern is at function offset {matches[0]:#x}, expected {build.clamp_offset:#x}")

    if seq[:len(FIXED_HEAD)] != FIXED_HEAD:
        raise ValidationError("unexpected instructions at the start of updateScale()")
    disp1 = _read_i32(data, fn_off + 0x1C)
    const1 = elf.double_at(fn_vaddr + 0x20 + disp1)
    if const1 != 1.0:
        raise ValidationError(f"movsd constant at function offset 0x1c loads {const1!r}, expected 1.0")
    if seq[0x20:0x26] != FIXED_CLAMP_PREFIX[:6]:
        raise ValidationError("unexpected clamp instruction sequence")
    if seq[0x26] != 0xE9:
        raise ValidationError("expected a relative jmp at the clamp branch")
    target1 = fn_vaddr + 0x2B + _read_i32(data, fn_off + 0x27)
    if seq[0x2B:0x30] != FIXED_AFTER_CLAMP[:5]:
        raise ValidationError("unexpected instructions after the clamp branch")
    if seq[0x30:0x34] != b"\x66\x0f\x28\xc1":
        raise ValidationError("expected movapd %xmm1,%xmm0 on the preferred-scale path")
    if seq[0x34] != 0xE9:
        raise ValidationError("expected a relative jmp after movapd")
    target2 = fn_vaddr + 0x39 + _read_i32(data, fn_off + 0x35)
    if target1 != target2:
        raise ValidationError("the two setScale jumps must share the same target")
    if seq[0x39:0x40] != FIXED_AFTER_JMP[:7]:
        raise ValidationError("unexpected instructions before the default-scale path")
    if seq[0x40:0x44] != FIXED_AFTER_JMP[7:11]:
        raise ValidationError("expected the default 1.0 movsd after the clamp sequence")
    disp2 = _read_i32(data, fn_off + 0x44)
    const2 = elf.double_at(fn_vaddr + 0x48 + disp2)
    if const2 != 1.0:
        raise ValidationError(f"default-path movsd constant is {const2!r}, expected 1.0")
    if seq[0x48] != 0xE9:
        raise ValidationError("expected a relative jmp on the default-scale path")
    target3 = fn_vaddr + 0x4D + _read_i32(data, fn_off + 0x49)
    if target3 != target1:
        raise ValidationError("the default-scale path must jump to the same setScale stub")
    plt = elf.plt_stub_for(SET_SCALE_SYMBOL)
    if plt is None:
        raise ValidationError("could not resolve the setScale() PLT stub")
    if plt != target1:
        raise ValidationError(
            f"clamp jumps to {target1:#x}, but setScale() PLT stub is {plt:#x}")


def validate_binary(data: bytes, label: str = "library",
                    supported: Sequence[SupportedBuild] = SUPPORTED_BUILDS,
                    installed_rpm_version: str | None = None) -> PatchPlan:
    """Validate the library and return the plan for patching it."""
    try:
        return _validate_binary(data, label, supported, installed_rpm_version)
    except ValidationError:
        raise
    except (struct.error, IndexError, KeyError, ValueError, OverflowError, UnicodeError) as exc:
        raise ValidationError(f"{label}: malformed ELF ({type(exc).__name__}: {exc})") from exc


def _validate_binary(data: bytes, label: str, supported: Sequence[SupportedBuild],
                     installed_rpm_version: str | None) -> PatchPlan:
    elf = Elf64(data, label)
    if elf.e_type != ET_DYN:
        raise ValidationError(f"{label}: not a shared object (e_type={elf.e_type})")
    if elf.e_machine != EM_X86_64:
        raise ValidationError(f"{label}: unsupported architecture (e_machine={elf.e_machine}, expected x86-64)")
    if not supported:
        raise ValidationError("no supported builds are configured")
    soname = elf.soname()
    expected_sonames = {b.soname for b in supported}
    if soname not in expected_sonames:
        raise ValidationError(f"{label}: unexpected SONAME {soname!r} (expected {', '.join(sorted(expected_sonames))})")

    digest = hashlib.sha256(data).hexdigest()
    build = next((b for b in supported if b.sha256 == digest), None)
    if build is None:
        raise ValidationError(
            f"{label}: unsupported build (sha256 {digest}); supported: "
            + ", ".join(b.name for b in supported))
    build_id = elf.build_id()
    if build_id != build.build_id:
        raise ValidationError(
            f"{label}: build ID {build_id} does not match the supported build ({build.build_id})")
    if installed_rpm_version is not None and installed_rpm_version != build.rpm_version:
        raise ValidationError(
            f"installed {build.rpm_name} is {installed_rpm_version}, supported build is {build.rpm_version}")

    symbols = elf.dynamic_symbols()
    if build.function not in symbols:
        raise ValidationError(f"{label}: symbol {build.function} not found in .dynsym")
    value, size, info = symbols[build.function]
    if (info & 0xF) != STT_FUNC:
        raise ValidationError(f"{label}: {build.function} is not a function symbol")
    if size != build.function_size:
        raise ValidationError(
            f"{label}: {build.function} is {size:#x} bytes, expected {build.function_size:#x}")
    fn_off = elf.vaddr_to_offset(value)
    _validate_sequence(elf, value, fn_off, build)
    return PatchPlan(build=build, source_sha256=digest, function_vaddr=value,
                     function_offset=fn_off, patch_file_offset=fn_off + build.patch_offset)


# --------------------------------------------------------------------------
# Patching
# --------------------------------------------------------------------------

def build_patched_bytes(data: bytes, plan: PatchPlan) -> bytes:
    off = plan.patch_file_offset
    if data[off] != 0xE9:
        raise ValidationError("patch location does not hold the expected jmp instruction")
    patched = bytearray(data)
    patched[off:off + 5] = NOP5
    patched = bytes(patched)
    if len(patched) != len(data):
        raise ValidationError("verification failed: the patch changed the file size")
    verify_patched_bytes(patched, plan)
    return patched


def verify_patched_bytes(data: bytes, plan: PatchPlan) -> None:
    off = plan.patch_file_offset
    if data[off - 6:off] != PATCHED_CLAMP_PREFIX[:6]:
        raise ValidationError("verification failed: clamp header does not precede the patch")
    if data[off:off + 5] != NOP5:
        raise ValidationError("verification failed: patch bytes are not in place")
    if data[off + 5:off + 15] != FIXED_AFTER_CLAMP:
        raise ValidationError("verification failed: instructions after the patch are unexpected")
    if data[off + 19:off + 19 + len(FIXED_AFTER_JMP)] != FIXED_AFTER_JMP:
        raise ValidationError("verification failed: default-scale path after the patch is unexpected")


# --------------------------------------------------------------------------
# Destination state / manifest
# --------------------------------------------------------------------------

MANIFEST_NAME = "manifest.json"
LINK_NAME = "libQt6WaylandClient.so.6"
MANIFEST_SCHEMA = 1
SYSTEM_PREFIXES = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/boot")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_BUILD_ID_RE = re.compile(r"[0-9a-f]{8,128}")
_LIBRARY_NAME_RE = re.compile(r"libQt6WaylandClient\.so\.6(?:\.[0-9]+)+")
_REQUIRED_MANIFEST_FIELDS = (
    "tool", "build", "source", "source_sha256", "source_build_id",
    "patched_file", "patched_sha256",
)


class ManifestError(StateError):
    """The manifest or the destination layout cannot be trusted."""


def _system_path(p: pathlib.Path) -> bool:
    resolved = str(p.resolve())
    return any(resolved == pre or resolved.startswith(pre + "/") for pre in SYSTEM_PREFIXES)


def _safe_child_name(name: object) -> str:
    """Validate a manifest-supplied file name: a plain library file name."""
    if not isinstance(name, str) or not name:
        raise ManifestError("patched_file must be a non-empty string")
    if "\x00" in name or "/" in name or "\\" in name:
        raise ManifestError(f"patched_file must be a plain file name, got {name!r}")
    if name in (".", "..") or os.path.basename(name) != name:
        raise ManifestError(f"unexpected patched_file name {name!r}")
    if not _LIBRARY_NAME_RE.fullmatch(name):
        raise ManifestError(f"unexpected patched_file name {name!r}")
    return name


def validate_manifest(obj: object) -> dict:
    """Strictly validate a parsed manifest. Raises ManifestError."""
    if not isinstance(obj, dict):
        raise ManifestError("manifest must be a JSON object")
    schema = obj.get("schema")
    if type(schema) is not int or schema != MANIFEST_SCHEMA:
        raise ManifestError(f"unsupported manifest schema {schema!r}")
    for field in _REQUIRED_MANIFEST_FIELDS:
        if field not in obj:
            raise ManifestError(f"manifest is missing required field {field!r}")
        value = obj[field]
        if not isinstance(value, str) or not value:
            raise ManifestError(f"manifest field {field!r} must be a non-empty string")
        if "\x00" in value:
            raise ManifestError(f"manifest field {field!r} contains a NUL byte")
    if not _SHA256_RE.fullmatch(obj["source_sha256"]):
        raise ManifestError("manifest source_sha256 is not a SHA-256 hex digest")
    if not _SHA256_RE.fullmatch(obj["patched_sha256"]):
        raise ManifestError("manifest patched_sha256 is not a SHA-256 hex digest")
    if not _BUILD_ID_RE.fullmatch(obj["source_build_id"]):
        raise ManifestError("manifest source_build_id is not a valid build ID")
    _safe_child_name(obj["patched_file"])
    patched_at = obj.get("patched_at")
    if patched_at is not None and not isinstance(patched_at, str):
        raise ManifestError("manifest patched_at must be a string")
    return obj


def resolve_manifest_build(manifest: dict,
                           supported: Sequence[SupportedBuild]) -> SupportedBuild:
    """Match a structurally valid manifest against a pinned supported build.

    A manifest is only trusted when every build-specific field (build name,
    source hash, build ID, patched file name and expected patched hash) equals
    the same SUPPORTED_BUILDS record. The manifest's own hashes are never used
    as independent proof of ownership.
    """
    for build in supported:
        if (manifest["build"] == build.name
                and manifest["source_sha256"] == build.sha256
                and manifest["source_build_id"] == build.build_id
                and manifest["patched_file"] == build.library_filename
                and manifest["patched_sha256"] == build.patched_sha256):
            return build
    raise ManifestError("manifest does not match any supported build")


def read_manifest(dest: pathlib.Path, *,
                  supported: Sequence[SupportedBuild] | None = None) -> dict | None:
    """Read and validate the manifest. Returns None only if none exists."""
    if supported is None:
        supported = SUPPORTED_BUILDS
    mf = dest / MANIFEST_NAME
    if not mf.exists() and not mf.is_symlink():
        return None
    try:
        st = mf.lstat()
    except OSError as exc:
        raise ManifestError(f"cannot stat {mf}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ManifestError(f"{mf} is not a regular file")
    try:
        text = mf.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(f"cannot read {mf}: {exc}") from exc
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise ManifestError(f"malformed manifest JSON: {exc}") from exc
    manifest = validate_manifest(obj)
    resolve_manifest_build(manifest, supported)
    return manifest


def _regular_file_sha(path: pathlib.Path) -> str | None:
    """SHA-256 of a regular, non-symlink file; None if it is anything else."""
    try:
        st = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def dest_state(dest: pathlib.Path, current_sha: str | None, *,
               supported: Sequence[SupportedBuild] | None = None) -> str:
    """Classify the destination directory.

    Returns one of: 'absent', 'empty', 'current', 'stale', 'corrupt', 'unexpected'.
    Never raises for malformed or hostile directory contents.
    """
    if supported is None:
        supported = SUPPORTED_BUILDS
    if not dest.exists() and not dest.is_symlink():
        return "absent"
    if dest.is_symlink() or not dest.is_dir():
        return "corrupt"
    try:
        entries = list(dest.iterdir())
    except OSError:
        return "corrupt"
    if not entries:
        return "empty"
    try:
        manifest = read_manifest(dest, supported=supported)
        if manifest is None:
            return "unexpected"
        build = resolve_manifest_build(manifest, supported)
    except ManifestError:
        return "corrupt"
    name = build.library_filename
    target = dest / name
    if _regular_file_sha(target) != build.patched_sha256:
        return "corrupt"
    link = dest / LINK_NAME
    try:
        if not link.is_symlink() or os.readlink(link) != name:
            return "corrupt"
    except OSError:
        return "corrupt"
    if current_sha is not None and build.sha256 != current_sha:
        return "stale"
    return "current"


def rollback(dest: pathlib.Path, *,
             supported: Sequence[SupportedBuild] | None = None) -> list[str]:
    """Remove files owned by this tool from dest, failing closed otherwise.

    Only direct children of a plain, non-system destination directory can be
    removed, and each one must be proven to belong to this tool: either via
    the validated manifest or, for legacy copies without a manifest, by
    matching the known patched SHA-256 of a supported build. Untrusted or
    malformed state causes a StateError before anything is deleted.
    """
    if supported is None:
        supported = SUPPORTED_BUILDS
    if _system_path(dest):
        raise StateError(f"refusing to modify a system directory: {dest}")
    if not dest.exists() and not dest.is_symlink():
        return []
    if dest.is_symlink() or not dest.is_dir():
        raise StateError(f"destination is not a plain directory: {dest}")
    removed: list[str] = []
    mf = dest / MANIFEST_NAME
    has_manifest = mf.exists() or mf.is_symlink()
    if has_manifest:
        try:
            manifest = read_manifest(dest, supported=supported)
            if manifest is None:
                raise StateError("refusing to roll back: manifest disappeared")
            build = resolve_manifest_build(manifest, supported)
        except ManifestError as exc:
            raise StateError(f"refusing to roll back: invalid manifest ({exc})") from exc
        name = build.library_filename
        target = dest / name
        actual = _regular_file_sha(target)
        if actual is None:
            raise StateError(f"refusing to roll back: {target} is not a regular file")
        if actual != build.patched_sha256:
            raise StateError(
                "refusing to roll back: patched file does not match the supported build's hash")
        link = dest / LINK_NAME
        if link.exists() or link.is_symlink():
            if not link.is_symlink() or os.readlink(link) != name:
                raise StateError(f"refusing to roll back: {link} is not the expected symlink")
            link.unlink()
            removed.append(LINK_NAME)
        target.unlink()
        removed.append(name)
        mf.unlink()
        removed.append(MANIFEST_NAME)
    else:
        by_digest = {b.patched_sha256: b.library_filename for b in supported}
        for filename in sorted(set(by_digest.values())):
            digest = _regular_file_sha(dest / filename)
            if digest is None or by_digest.get(digest) != filename:
                continue
            link = dest / LINK_NAME
            if link.is_symlink():
                try:
                    if os.readlink(link) == filename:
                        link.unlink()
                        removed.append(LINK_NAME)
                except OSError:
                    pass
            (dest / filename).unlink()
            removed.append(filename)
    try:
        dest.rmdir()
    except OSError:
        pass
    return removed


def _rpm_query(name: str) -> str | None:
    try:
        out = subprocess.run(["rpm", "-q", "--qf", "%{version}-%{release}.%{arch}", name],
                             capture_output=True, text=True)
    except FileNotFoundError:
        return None
    if out.returncode != 0:
        return None
    value = out.stdout.strip()
    return value or None


def _find_system_library() -> pathlib.Path:
    try:
        out = subprocess.run(["ldconfig", "-p"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValidationError(f"cannot run ldconfig -p: {exc}") from exc
    for line in out.splitlines():
        if "libQt6WaylandClient.so.6 " in line and "x86-64" in line:
            return pathlib.Path(line.split("=>")[-1].strip()).resolve()
    raise ValidationError("libQt6WaylandClient.so.6 not found in the dynamic linker cache")


# --------------------------------------------------------------------------
# Install
# --------------------------------------------------------------------------

def install(source: pathlib.Path, dest: pathlib.Path, *,
            supported: Sequence[SupportedBuild] = SUPPORTED_BUILDS,
            rpm_lookup=_rpm_query, out=print) -> int:
    """Validate and install the patched user-local copy. Returns exit code."""
    if _system_path(dest):
        raise StateError(f"refusing to write into a system directory: {dest}")
    src = source.resolve()
    if not src.is_file():
        raise ValidationError(f"{src} does not exist or is not a regular file")
    data = src.read_bytes()
    digest = hashlib.sha256(data).hexdigest()

    plan = validate_binary(data, str(src), supported=supported)
    # Check the installed package version as well, when rpm is available.
    actual_rpm = rpm_lookup(plan.build.rpm_name)
    if actual_rpm is not None and actual_rpm != plan.build.rpm_version:
        raise ValidationError(
            f"installed {plan.build.rpm_name} is {actual_rpm}, supported build is {plan.build.rpm_version}")

    state = dest_state(dest, digest, supported=supported)
    if state == "current":
        out(f"already patched: {dest} matches the installed library; nothing to do")
        return 0
    if state == "stale":
        out("stale patched library: the installed Qt library has changed since the copy was built.")
        out(f"run: {pathlib.Path(sys.argv[0]).name} --rollback, then re-run this tool")
        return 2
    if state in ("unexpected", "corrupt"):
        out(f"{dest} contains unexpected files (no valid manifest); refusing to overwrite.")
        out(f"run: {pathlib.Path(sys.argv[0]).name} --rollback  (removes only this tool's files)")
        return 2

    patched = build_patched_bytes(data, plan)
    patched_sha = hashlib.sha256(patched).hexdigest()
    if patched_sha != plan.build.patched_sha256:
        raise ValidationError("verification failed: patched digest does not match the supported build")
    verify_patched_bytes(patched, plan)

    target_name = src.name
    try:
        _safe_child_name(target_name)
    except ManifestError as exc:
        raise ValidationError(f"unexpected library file name {target_name!r}") from exc

    dest.mkdir(parents=True, exist_ok=True)
    target = dest / target_name
    link = dest / LINK_NAME

    # Write atomically, then verify by re-reading before touching the final name.
    fd, tmp_name = tempfile.mkstemp(prefix=".patched-", dir=str(dest))
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(patched)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o755)
        reread = tmp.read_bytes()
        if hashlib.sha256(reread).hexdigest() != patched_sha:
            raise ValidationError("verification failed: written file does not match the expected hash")
        verify_patched_bytes(reread, plan)
        os.replace(tmp, target)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise

    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(target_name)

    manifest = {
        "schema": 1,
        "tool": pathlib.Path(sys.argv[0]).name,
        "build": plan.build.name,
        "source": str(src),
        "source_sha256": plan.source_sha256,
        "source_build_id": plan.build.build_id,
        "patched_file": target_name,
        "patched_sha256": patched_sha,
        "patched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (dest / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")
    out(f"patched copy written: {target}")
    out(f"symlink:              {link} -> {target_name}")
    out("test it with:         LD_LIBRARY_PATH=" + str(dest) + " <qt-app>")
    out("rollback with:        " + pathlib.Path(sys.argv[0]).name + " --rollback")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def default_dest() -> pathlib.Path:
    return pathlib.Path.home() / ".local/lib/qt-fractional-scale-patch"


def status(source: pathlib.Path, dest: pathlib.Path, *,
           supported: Sequence[SupportedBuild] = SUPPORTED_BUILDS,
           rpm_lookup=_rpm_query, out=print) -> int:
    src = source.resolve()
    print_ = out
    print_(f"library:  {src}")
    try:
        data = src.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        print_(f"sha256:   {digest}")
        try:
            elf = Elf64(data, str(src))
            print_(f"soname:   {elf.soname()}")
            print_(f"build id: {elf.build_id()}")
        except ValidationError as exc:
            print_(f"error:    {exc}")
            return 2
        build = next((b for b in supported if b.sha256 == digest), None)
        if build:
            print_(f"supported: yes ({build.name})")
        else:
            print_(f"supported: no (supported: {', '.join(b.name for b in supported)})")
        for b in supported:
            rv = rpm_lookup(b.rpm_name)
            if rv is not None:
                print_(f"rpm:      {b.rpm_name} {rv} (expected {b.rpm_version})")
        state = dest_state(dest, digest, supported=supported)
        print_(f"patched:  {dest}: {state}")
        if state == "stale":
            print_("warning: the patched copy was built from a different Qt library version; "
                   "run --rollback then re-run to rebuild it")
        return 0 if state in ("absent", "empty", "current") else 2
    except (OSError, ValidationError) as exc:
        print_(f"error: {exc}")
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Create a validated user-local patched copy of libQt6WaylandClient.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dest", type=pathlib.Path, default=default_dest(),
                    help="destination directory for the patched copy (default: %(default)s)")
    ap.add_argument("--source", type=pathlib.Path, default=None,
                    help="library to patch (default: the installed libQt6WaylandClient.so.6)")
    ap.add_argument("--status", action="store_true", help="show the current state and exit")
    ap.add_argument("--rollback", action="store_true",
                    help="remove the patched copy and manifest from the destination")
    args = ap.parse_args(argv)

    try:
        if args.rollback:
            removed = rollback(args.dest)
            if removed:
                print(f"removed from {args.dest}: {', '.join(removed)}")
            else:
                print(f"nothing to roll back in {args.dest}")
            print("The system library was never modified; remove any LD_LIBRARY_PATH entry pointing at the old directory.")
            return 0
        source = args.source if args.source is not None else _find_system_library()
        if args.status:
            return status(source, args.dest)
        return install(source, args.dest)
    except StateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
