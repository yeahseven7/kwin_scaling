# SPDX-FileCopyrightText: 2026 KDE Scaling contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic ELF64 fixture builder for the patcher tests.

Builds a minimal little-endian ELF64 shared object with the sections the
hardened patcher reads: .note.gnu.build-id, .dynstr, .dynsym, .rela.plt,
.dynamic, .plt.sec, .rodata, .text and .shstrtab. Virtual addresses equal file
offsets so the fixture is easy to reason about. The rendered updateScale()
instruction sequence is the real one; only the relative targets point at the
fixture's own PLT stub and constant.

This module never touches any installed library.
"""

from __future__ import annotations

import hashlib
import struct

UPDATE_SCALE_SYMBOL = "_ZN15QtWaylandClient14QWaylandWindow11updateScaleEv"
SET_SCALE_SYMBOL = "_ZN15QtWaylandClient14QWaylandWindow8setScaleEd"
DUMMY_SYMBOL = "dummy_plt_target"

FUNCTION_SIZE = 0x127
CLAMP_OFFSET = 0x20
PATCH_OFFSET = 0x26

_RODATA_ADDR = 0x1000
_TEXT_ADDR = 0x2000
_FN_VADDR = 0x2040
_PLT_ADDR = 0x3000


def _function_sequence(fn_vaddr: int, plt_stub: int, const_addr: int,
                       ja_disp: int = 0x0A,
                       second_jmp_target: int | None = None) -> bytes:
    head = bytes.fromhex("f30f1efa488b47404885c0744380782800742df20f104820f20f1005")
    disp1 = const_addr - (fn_vaddr + 0x20)
    rel1 = plt_stub - (fn_vaddr + 0x2B)
    nop1 = bytes.fromhex("0f1f440000")
    movapd = bytes.fromhex("660f28c1")
    t2 = plt_stub if second_jmp_target is None else second_jmp_target
    rel2 = t2 - (fn_vaddr + 0x39)
    nop2 = bytes.fromhex("0f1f8000000000")
    disp2 = const_addr - (fn_vaddr + 0x48)
    rel3 = plt_stub - (fn_vaddr + 0x4D)
    nop3 = bytes.fromhex("0f1f00")
    seq = (head
           + struct.pack("<i", disp1)
           + bytes.fromhex("660f2fc8")
           + bytes([0x77, ja_disp & 0xFF])
           + b"\xe9" + struct.pack("<i", rel1)
           + nop1 + movapd
           + b"\xe9" + struct.pack("<i", rel2)
           + nop2
           + bytes.fromhex("f20f1005") + struct.pack("<i", disp2)
           + b"\xe9" + struct.pack("<i", rel3)
           + nop3)
    assert len(seq) == 0x50, len(seq)
    return seq


def build_fixture(*, build_id: bytes | None = None,
                  soname: str = "libQt6WaylandClient.so.6",
                  e_type: int = 3,
                  e_machine: int = 62,
                  const_value: float = 1.0,
                  ja_disp: int = 0x0A,
                  symbol_size: int = FUNCTION_SIZE,
                  function_override: bytes | None = None,
                  extra_clamp_at: int | None = None,
                  second_jmp_target: int | None = None,
                  plt_target_offset: int = 0) -> tuple[bytes, dict]:
    """Return (elf_bytes, metadata).

    plt_target_offset shifts the jmp target away from the real setScale stub
    (used to test the PLT validation); extra_clamp_at inserts a second copy of
    the clamp opcode pattern at that function offset.
    """
    if build_id is None:
        build_id = bytes(range(20))

    strtab = bytearray(b"\x00")
    offsets = {}

    def add_str(s: str) -> int:
        o = len(strtab)
        offsets[s] = o
        strtab.extend(s.encode() + b"\x00")
        return o

    for s in (UPDATE_SCALE_SYMBOL, SET_SCALE_SYMBOL, DUMMY_SYMBOL, soname):
        add_str(s)

    fn_vaddr = _FN_VADDR
    plt_stub = _PLT_ADDR + 16 + plt_target_offset  # setScale is rela.plt index 1

    seq = function_override
    if seq is None:
        seq = _function_sequence(fn_vaddr, plt_stub, _RODATA_ADDR,
                                 ja_disp=ja_disp,
                                 second_jmp_target=second_jmp_target)
    fn_bytes = bytearray(seq + b"\x90" * (FUNCTION_SIZE - len(seq)))
    if extra_clamp_at is not None:
        fn_bytes[extra_clamp_at:extra_clamp_at + 7] = bytes.fromhex("660f2fc8770ae9")
    fn_bytes = bytes(fn_bytes[:FUNCTION_SIZE])

    note = struct.pack("<III", 4, len(build_id), 3) + b"GNU\x00" + build_id
    if len(note) % 4:
        note += b"\x00" * (4 - len(note) % 4)

    # Section indices: 0 null, 1 note, 2 dynstr, 3 dynsym, 4 rela.plt,
    # 5 dynamic, 6 rodata, 7 text, 8 plt.sec, 9 shstrtab
    text_shndx = 7

    def sym(name_off: int, value: int, size: int) -> bytes:
        return struct.pack("<IBBHQQ", name_off, 0x12, 0, text_shndx, value, size)

    dynsym = (b"\x00" * 24
              + sym(offsets[DUMMY_SYMBOL], 0x1500, 0x10)
              + sym(offsets[UPDATE_SCALE_SYMBOL], fn_vaddr, symbol_size)
              + sym(offsets[SET_SCALE_SYMBOL], 0x1600, 0x10))

    rela = (struct.pack("<QQq", 0, (1 << 32) | 7, 0)
            + struct.pack("<QQq", 0, (3 << 32) | 7, 0))
    dynamic = struct.pack("<qQ", 14, offsets[soname]) + struct.pack("<qQ", 0, 0)
    rodata = struct.pack("<d", const_value)
    text = b"\x90" * (fn_vaddr - _TEXT_ADDR) + fn_bytes
    text += b"\x90" * (0x200 - len(text))
    plt = b"\x90" * 32

    names = [".note.gnu.build-id", ".dynstr", ".dynsym", ".rela.plt", ".dynamic",
             ".rodata", ".text", ".plt.sec", ".shstrtab"]
    shstr = bytearray(b"\x00")
    name_off = {}
    for n in names:
        name_off[n] = len(shstr)
        shstr.extend(n.encode() + b"\x00")

    data = bytearray(64 + 2 * 56)  # ELF header + 2 program headers (filled later)
    sections = []

    def place(name: str, stype: int, flags: int, addr: int | None, blob: bytes,
              link: int = 0, info: int = 0, align: int = 1, entsize: int = 0):
        nonlocal data
        if addr is not None:
            if len(data) > addr:
                raise AssertionError(f"{name}: layout overlaps ({len(data):#x} > {addr:#x})")
            data.extend(b"\x00" * (addr - len(data)))
        while len(data) % max(align, 1):
            data.append(0)
        off = len(data)
        eff_addr = off if addr is None else addr
        if addr is not None:
            assert off == addr, (name, hex(off), hex(addr))
        data.extend(blob)
        sections.append([name, stype, flags, eff_addr, off, len(blob), link, info,
                         align, entsize])

    place(".note.gnu.build-id", 7, 2, None, note, align=4)
    place(".dynstr", 3, 2, None, bytes(strtab))
    place(".dynsym", 11, 2, None, dynsym, link=2, entsize=24, align=8)
    place(".rela.plt", 4, 2, None, rela, link=3, info=8, entsize=24, align=8)
    place(".dynamic", 6, 3, None, dynamic, link=2, align=8, entsize=16)
    place(".rodata", 1, 2, _RODATA_ADDR, rodata)
    place(".text", 1, 6, _TEXT_ADDR, text, align=64)
    place(".plt.sec", 1, 6, _PLT_ADDR, plt, align=16)
    place(".shstrtab", 3, 0, None, bytes(shstr))

    while len(data) % 8:
        data.append(0)
    e_shoff = len(data)
    shdr = bytearray(b"\x00" * 64)
    for (name, stype, flags, addr, off, size, link, info, align, entsize) in sections:
        shdr += struct.pack("<IIQQQQIIQQ", name_off[name], stype, flags, addr, off,
                            size, link, info, align, entsize)
    data.extend(shdr)

    total = len(data)
    e_ident = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"\x00" * 8
    hdr = e_ident + struct.pack("<HHIQQQIHHHHHH",
                                e_type, e_machine, 1, 0, 64, e_shoff, 0,
                                64, 56, 2, 64, 10, 9)
    data[0:64] = hdr
    note_sec = sections[0]
    ph = struct.pack("<IIQQQQQQ", 1, 7, 0, 0, 0, total, total, 0x1000)
    ph += struct.pack("<IIQQQQQQ", 4, 4, note_sec[4], note_sec[4], 0,
                      note_sec[5], note_sec[5], 4)
    data[64:64 + 112] = ph

    result = bytes(data)
    patched = bytearray(result)
    patch_at = fn_vaddr + PATCH_OFFSET
    patched[patch_at:patch_at + 5] = bytes.fromhex("0f1f440000")
    meta = {
        "function_vaddr": fn_vaddr,
        "function_offset": fn_vaddr,
        "function_size": FUNCTION_SIZE,
        "clamp_offset": CLAMP_OFFSET,
        "patch_offset": PATCH_OFFSET,
        "sha256": hashlib.sha256(result).hexdigest(),
        "patched_sha256": hashlib.sha256(bytes(patched)).hexdigest(),
        "build_id": build_id.hex(),
        "soname": soname,
    }
    return result, meta
