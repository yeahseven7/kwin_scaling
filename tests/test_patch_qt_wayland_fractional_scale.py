# SPDX-FileCopyrightText: 2026 KDE Scaling contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/patch-qt-wayland-fractional-scale.py.

All tests use synthetic ELF fixtures from tests/elf_fixture.py. They never
open, patch or write to the host's installed Qt library.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import struct
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"

_spec = importlib.util.spec_from_file_location(
    "qt_patch_tool", TOOLS / "patch-qt-wayland-fractional-scale.py")
patcher = importlib.util.module_from_spec(_spec)
sys.modules["qt_patch_tool"] = patcher
_spec.loader.exec_module(patcher)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import elf_fixture  # noqa: E402


def make_build(meta: dict, **overrides) -> object:
    fields = dict(
        name="test fixture build",
        rpm_name="qt6-qtwayland",
        rpm_version="6.12.1-1.fc45.x86_64",
        soname="libQt6WaylandClient.so.6",
        sha256=meta["sha256"],
        build_id=meta["build_id"],
        function=patcher.UPDATE_SCALE_SYMBOL,
        function_size=meta["function_size"],
        clamp_offset=meta["clamp_offset"],
        patch_offset=meta["patch_offset"],
    )
    fields.update(overrides)
    return patcher.SupportedBuild(**fields)


class ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data, self.meta = elf_fixture.build_fixture()
        self.build = make_build(self.meta)

    def validate(self, data: bytes | None = None, build=None, **kwargs):
        return patcher.validate_binary(
            data if data is not None else self.data, "fixture",
            supported=(build or self.build,), **kwargs)

    def assertFails(self, fragment: str, data: bytes | None = None, build=None, **kwargs):
        with self.assertRaises(patcher.ValidationError) as cm:
            self.validate(data, build, **kwargs)
        self.assertIn(fragment, str(cm.exception))

    # --- accepted ---------------------------------------------------------

    def test_supported_fixture_validates(self):
        plan = self.validate()
        self.assertEqual(plan.source_sha256, self.meta["sha256"])
        self.assertEqual(plan.function_vaddr, self.meta["function_vaddr"])
        self.assertEqual(plan.patch_file_offset,
                         self.meta["function_offset"] + self.meta["patch_offset"])

    # --- rejected ---------------------------------------------------------

    def test_unknown_build_rejected(self):
        data = bytearray(self.data)
        data[elf_fixture._TEXT_ADDR + 0x1F0] = 0x91  # padding byte, keeps ELF valid
        self.assertFails("unsupported build", bytes(data), self.build)

    def test_wrong_architecture_rejected(self):
        data, meta = elf_fixture.build_fixture(e_machine=0xB7)  # AArch64
        self.assertFails("unsupported architecture", data, make_build(meta))

    def test_not_a_shared_object_rejected(self):
        data, meta = elf_fixture.build_fixture(e_type=2)  # ET_EXEC
        self.assertFails("not a shared object", data, make_build(meta))

    def test_not_an_elf_rejected(self):
        self.assertFails("not an ELF file", b"not an elf")

    def test_wrong_soname_rejected(self):
        data, _meta = elf_fixture.build_fixture(soname="libQt6WaylandClient.so.5")
        self.assertFails("unexpected SONAME", data, self.build)

    def test_missing_clamp_pattern_rejected(self):
        fn = bytearray(self.data[self.meta["function_vaddr"]:
                                 self.meta["function_vaddr"] + 0x50])
        fn[0x20:0x24] = b"\x90\x90\x90\x90"
        data, meta = elf_fixture.build_fixture(function_override=bytes(fn))
        self.assertFails("clamp pattern", data, make_build(meta))

    def test_multiple_patterns_rejected(self):
        data, meta = elf_fixture.build_fixture(extra_clamp_at=0x60)
        self.assertFails("exactly one clamp pattern", data, make_build(meta))

    def test_changed_ja_displacement_rejected(self):
        data, meta = elf_fixture.build_fixture(ja_disp=0x0B)
        self.assertFails("clamp pattern", data, make_build(meta))

    def test_changed_movapd_sequence_rejected(self):
        fn = bytearray(self.data[self.meta["function_vaddr"]:
                                 self.meta["function_vaddr"] + 0x50])
        fn[0x30:0x34] = b"\x90\x90\x90\x90"
        data, meta = elf_fixture.build_fixture(function_override=bytes(fn))
        self.assertFails("movapd", data, make_build(meta))

    def test_changed_default_path_sequence_rejected(self):
        fn = bytearray(self.data[self.meta["function_vaddr"]:
                                 self.meta["function_vaddr"] + 0x50])
        fn[0x48] = 0x90
        data, meta = elf_fixture.build_fixture(function_override=bytes(fn))
        self.assertFails("default-scale path", data, make_build(meta))

    def test_constant_not_one_rejected(self):
        data, meta = elf_fixture.build_fixture(const_value=2.0)
        self.assertFails("expected 1.0", data, make_build(meta))

    def test_jump_targets_must_agree(self):
        data, meta = elf_fixture.build_fixture(second_jmp_target=elf_fixture._PLT_ADDR)
        self.assertFails("same target", data, make_build(meta))

    def test_jump_must_target_set_scale_plt(self):
        data, meta = elf_fixture.build_fixture(plt_target_offset=16)
        self.assertFails("setScale() PLT stub", data, make_build(meta))

    def test_symbol_size_mismatch_rejected(self):
        self.assertFails("bytes, expected", build=make_build(self.meta, function_size=0x100))

    def test_build_id_mismatch_rejected(self):
        self.assertFails("build ID", build=make_build(self.meta, build_id="00" * 20))

    def test_rpm_version_mismatch_rejected(self):
        self.assertFails("installed", build=self.build,
                         installed_rpm_version="6.13.0-1.fc45.x86_64")

    def test_patch_offset_mismatch_rejected(self):
        self.assertFails("clamp pattern is at function offset",
                         build=make_build(self.meta, clamp_offset=0x24))


class PatchedBytesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data, self.meta = elf_fixture.build_fixture()
        self.build = make_build(self.meta)
        self.plan = patcher.validate_binary(self.data, "fixture", supported=(self.build,))

    def test_patch_only_changes_the_jmp(self):
        patched = patcher.build_patched_bytes(self.data, self.plan)
        off = self.plan.patch_file_offset
        self.assertEqual(patched[off:off + 5], patcher.NOP5)
        self.assertEqual(patched[:off], self.data[:off])
        self.assertEqual(patched[off + 5:], self.data[off + 5:])
        patcher.verify_patched_bytes(patched, self.plan)

    def test_corrupted_patch_fails_verification(self):
        patched = bytearray(patcher.build_patched_bytes(self.data, self.plan))
        off = self.plan.patch_file_offset
        patched[off] = 0x90
        with self.assertRaises(patcher.ValidationError):
            patcher.verify_patched_bytes(bytes(patched), self.plan)


class InstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.src_dir = self.root / "src"
        self.src_dir.mkdir()
        self.src = self.src_dir / "libQt6WaylandClient.so.6.12.1"
        self.data, self.meta = elf_fixture.build_fixture()
        self.src.write_bytes(self.data)
        self.build = make_build(self.meta)
        self.dest = self.root / "dest"

    def install(self, **kwargs):
        messages: list[str] = []
        code = patcher.install(self.src, self.dest, supported=(self.build,),
                               rpm_lookup=lambda _name: None, out=messages.append,
                               **kwargs)
        return code, "\n".join(messages)

    def test_install_creates_verified_copy_and_manifest(self):
        code, _ = self.install()
        self.assertEqual(code, 0)
        target = self.dest / self.src.name
        self.assertTrue(target.is_file())
        patched = target.read_bytes()
        off = self.meta["function_vaddr"] + self.meta["patch_offset"]
        self.assertEqual(patched[off:off + 5], patcher.NOP5)
        self.assertEqual(self.src.read_bytes(), self.data)  # source untouched
        manifest = json.loads((self.dest / "manifest.json").read_text())
        self.assertEqual(manifest["source_sha256"], self.meta["sha256"])
        self.assertEqual(manifest["source_build_id"], self.meta["build_id"])
        self.assertEqual(manifest["patched_file"], self.src.name)
        link = self.dest / "libQt6WaylandClient.so.6"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), target.resolve())

    def test_second_install_is_a_noop(self):
        self.assertEqual(self.install()[0], 0)
        target = self.dest / self.src.name
        before = target.stat().st_mtime_ns
        code, out = self.install()
        self.assertEqual(code, 0)
        self.assertIn("already patched", out)
        self.assertEqual(target.stat().st_mtime_ns, before)

    def test_existing_destination_without_manifest_refused(self):
        self.dest.mkdir()
        (self.dest / self.src.name).write_bytes(b"pre-existing")
        code, out = self.install()
        self.assertEqual(code, 2)
        self.assertIn("unexpected", out)
        self.assertEqual((self.dest / self.src.name).read_bytes(), b"pre-existing")

    def test_failed_verification_blocks_write(self):
        with mock.patch.object(patcher, "verify_patched_bytes",
                               side_effect=patcher.ValidationError("simulated failure")):
            with self.assertRaises(patcher.ValidationError):
                patcher.install(self.src, self.dest, supported=(self.build,),
                                rpm_lookup=lambda _n: None, out=lambda _s: None)
        self.assertFalse((self.dest / self.src.name).exists())
        if self.dest.exists():
            self.assertEqual(list(self.dest.iterdir()), [])

    def test_rpm_mismatch_rejected(self):
        with self.assertRaises(patcher.ValidationError):
            patcher.install(self.src, self.dest, supported=(self.build,),
                            rpm_lookup=lambda _n: "6.13.0-1.fc45.x86_64",
                            out=lambda _s: None)
        self.assertFalse(self.dest.exists())

    def test_system_destination_refused(self):
        with self.assertRaises(patcher.StateError):
            patcher.install(self.src, pathlib.Path("/usr/lib/qt-test-dest"),
                            supported=(self.build,), rpm_lookup=lambda _n: None,
                            out=lambda _s: None)

    def test_stale_and_corrupt_states(self):
        self.assertEqual(self.install()[0], 0)
        self.assertEqual(patcher.dest_state(self.dest, self.meta["sha256"]), "current")
        self.assertEqual(patcher.dest_state(self.dest, "0" * 64), "stale")
        target = self.dest / self.src.name
        corrupted = bytearray(target.read_bytes())
        corrupted[64] ^= 0xFF
        target.write_bytes(bytes(corrupted))
        self.assertEqual(patcher.dest_state(self.dest, self.meta["sha256"]), "corrupt")

    def test_status_reports_current_and_stale(self):
        self.install()
        msgs: list[str] = []
        code = patcher.status(self.src, self.dest, supported=(self.build,),
                              rpm_lookup=lambda _n: None, out=msgs.append)
        self.assertEqual(code, 0)
        self.assertTrue(any("supported: yes" in m for m in msgs))
        self.assertTrue(any("current" in m for m in msgs))

    def test_rollback_removes_copy(self):
        self.install()
        removed = patcher.rollback(self.dest)
        self.assertIn("manifest.json", removed)
        self.assertFalse(self.dest.exists())

    def test_rollback_cleans_legacy_directory_without_manifest(self):
        self.dest.mkdir()
        (self.dest / "libQt6WaylandClient.so.6.12.1").write_bytes(b"legacy")
        (self.dest / "libQt6WaylandClient.so.6").symlink_to("libQt6WaylandClient.so.6.12.1")
        removed = patcher.rollback(self.dest)
        self.assertIn("libQt6WaylandClient.so.6.12.1", removed)
        self.assertFalse(self.dest.exists())

    def test_cli_rollback(self):
        self.install()
        self.assertEqual(patcher.main(["--dest", str(self.dest), "--rollback"]), 0)
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
