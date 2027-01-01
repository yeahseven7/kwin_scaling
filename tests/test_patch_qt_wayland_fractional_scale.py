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


def patch_supported(testcase, *builds) -> None:
    """Point the module's SUPPORTED_BUILDS at synthetic fixtures for this test."""
    original = patcher.SUPPORTED_BUILDS
    patcher.SUPPORTED_BUILDS = tuple(builds)
    testcase.addCleanup(setattr, patcher, "SUPPORTED_BUILDS", original)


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
        library_filename="libQt6WaylandClient.so.6.12.1",
        patched_sha256=meta["patched_sha256"],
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
        patch_supported(self, self.build)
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
        plan = patcher.validate_binary(self.data, "fixture", supported=(self.build,))
        patched = patcher.build_patched_bytes(self.data, plan)
        (self.dest / "libQt6WaylandClient.so.6.12.1").write_bytes(patched)
        (self.dest / "libQt6WaylandClient.so.6").symlink_to("libQt6WaylandClient.so.6.12.1")
        removed = patcher.rollback(self.dest, supported=(self.build,))
        self.assertIn("libQt6WaylandClient.so.6.12.1", removed)
        self.assertFalse(self.dest.exists())

    def test_cli_rollback(self):
        self.install()
        self.assertEqual(patcher.main(["--dest", str(self.dest), "--rollback"]), 0)
        self.assertFalse(self.dest.exists())


class RollbackSecurityTests(unittest.TestCase):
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
        patch_supported(self, self.build)
        self.dest = self.root / "dest"
        self.patched = self.patched_bytes()

    def patched_bytes(self) -> bytes:
        plan = patcher.validate_binary(self.data, "fixture", supported=(self.build,))
        return patcher.build_patched_bytes(self.data, plan)

    def install(self) -> None:
        code = patcher.install(self.src, self.dest, supported=(self.build,),
                               rpm_lookup=lambda _n: None, out=lambda _s: None)
        self.assertEqual(code, 0)

    def manifest(self, **overrides) -> dict:
        m = {
            "schema": 1,
            "tool": "test",
            "build": self.build.name,
            "source": str(self.src),
            "source_sha256": self.meta["sha256"],
            "source_build_id": self.meta["build_id"],
            "patched_file": self.src.name,
            "patched_sha256": self.meta["patched_sha256"],
            "patched_at": "2027-01-01T00:00:00+00:00",
        }
        m.update(overrides)
        return m

    def write_manifest(self, m: dict) -> None:
        (self.dest / "manifest.json").write_text(json.dumps(m))

    def test_rollback_refuses_system_destination(self):
        with self.assertRaises(patcher.StateError):
            patcher.rollback(pathlib.Path("/usr/lib"))

    def test_rollback_rejects_path_traversal(self):
        self.install()
        outside = self.root / "outside.txt"
        outside.write_text("keep me")
        self.write_manifest(self.manifest(patched_file="../outside.txt"))
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue(outside.exists())
        self.assertTrue((self.dest / self.src.name).exists())

    def test_rollback_rejects_absolute_path(self):
        self.install()
        outside = self.root / "outside-abs.bin"
        outside.write_bytes(self.patched)
        self.write_manifest(self.manifest(patched_file=str(outside)))
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue(outside.exists())
        self.assertTrue((self.dest / self.src.name).exists())

    def test_rollback_rejects_nested_path(self):
        self.install()
        sub = self.dest / "sub"
        sub.mkdir()
        (sub / self.src.name).write_bytes(self.patched)
        self.write_manifest(self.manifest(patched_file=f"sub/{self.src.name}"))
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue((sub / self.src.name).exists())

    def test_rollback_rejects_unexpected_filename(self):
        self.install()
        (self.dest / "evil.so").write_bytes(self.patched)
        self.write_manifest(self.manifest(patched_file="evil.so"))
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue((self.dest / "evil.so").exists())
        self.assertTrue((self.dest / self.src.name).exists())

    def test_rollback_refuses_symlinked_patched_library(self):
        self.install()
        outside = self.root / "outside-lib"
        outside.write_bytes(self.patched)  # same bytes/hash, but a symlink
        target = self.dest / self.src.name
        target.unlink()
        target.symlink_to(outside)
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue(outside.exists())
        self.assertTrue(target.is_symlink())

    def test_rollback_refuses_unexpected_symlink_target(self):
        self.install()
        link = self.dest / "libQt6WaylandClient.so.6"
        link.unlink()
        link.symlink_to("/etc/hostname")
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue((self.dest / self.src.name).exists())

    def test_rollback_preserves_unrelated_files(self):
        self.install()
        (self.dest / "notes.txt").write_text("unrelated")
        removed = patcher.rollback(self.dest, supported=(self.build,))
        self.assertIn("manifest.json", removed)
        self.assertTrue((self.dest / "notes.txt").exists())
        self.assertFalse((self.dest / self.src.name).exists())
        self.assertFalse((self.dest / "libQt6WaylandClient.so.6").exists())

    def test_rollback_legacy_preserves_unrelated_files(self):
        self.dest.mkdir()
        (self.dest / self.src.name).write_bytes(self.patched)
        (self.dest / "libQt6WaylandClient.so.6").symlink_to(self.src.name)
        (self.dest / "keep.txt").write_text("keep")
        removed = patcher.rollback(self.dest, supported=(self.build,))
        self.assertIn(self.src.name, removed)
        self.assertIn("libQt6WaylandClient.so.6", removed)
        self.assertTrue((self.dest / "keep.txt").exists())

    def test_rollback_legacy_requires_proven_ownership(self):
        self.dest.mkdir()
        (self.dest / self.src.name).write_bytes(b"not our patched library")
        removed = patcher.rollback(self.dest, supported=(self.build,))
        self.assertEqual(removed, [])
        self.assertTrue((self.dest / self.src.name).exists())

    def test_rollback_malformed_manifest_leaves_files(self):
        self.install()
        (self.dest / "manifest.json").write_text("{not json")
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue((self.dest / self.src.name).exists())
        self.assertTrue((self.dest / "manifest.json").exists())

    def test_rollback_corrupted_manifest_leaves_files(self):
        self.install()
        self.write_manifest(self.manifest(patched_sha256="0" * 64))
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue((self.dest / self.src.name).exists())


class ManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.dest = self.root / "dest"
        self.dest.mkdir()
        self.data, self.meta = elf_fixture.build_fixture()
        self.build = make_build(self.meta)
        patch_supported(self, self.build)
        plan = patcher.validate_binary(self.data, "fixture", supported=(self.build,))
        self.patched = patcher.build_patched_bytes(self.data, plan)
        self.valid = {
            "schema": 1,
            "tool": "test",
            "build": self.build.name,
            "source": str(self.root / "libQt6WaylandClient.so.6.12.1"),
            "source_sha256": self.meta["sha256"],
            "source_build_id": self.meta["build_id"],
            "patched_file": "libQt6WaylandClient.so.6.12.1",
            "patched_sha256": self.meta["patched_sha256"],
            "patched_at": "2027-01-01T00:00:00+00:00",
        }

    def put_manifest(self, obj=None, raw: str | None = None) -> None:
        text = raw if raw is not None else json.dumps(self.valid if obj is None else obj)
        (self.dest / "manifest.json").write_text(text)

    def put_patched(self) -> None:
        (self.dest / "libQt6WaylandClient.so.6.12.1").write_bytes(self.patched)
        (self.dest / "libQt6WaylandClient.so.6").symlink_to("libQt6WaylandClient.so.6.12.1")

    def test_valid_manifest_and_state(self):
        self.put_manifest()
        self.put_patched()
        m = patcher.read_manifest(self.dest)
        self.assertEqual(m["patched_file"], "libQt6WaylandClient.so.6.12.1")
        self.assertEqual(patcher.dest_state(self.dest, self.meta["sha256"]), "current")
        self.assertEqual(patcher.dest_state(self.dest, "0" * 64), "stale")

    def test_invalid_json_rejected(self):
        self.put_manifest(raw="{not json")
        with self.assertRaises(patcher.ManifestError):
            patcher.read_manifest(self.dest)
        self.assertEqual(patcher.dest_state(self.dest, None), "corrupt")

    def test_json_array_rejected(self):
        self.put_manifest(obj=[])
        with self.assertRaises(patcher.ManifestError):
            patcher.read_manifest(self.dest)

    def test_missing_required_field_rejected(self):
        m = dict(self.valid)
        del m["patched_sha256"]
        self.put_manifest(obj=m)
        with self.assertRaises(patcher.ManifestError):
            patcher.read_manifest(self.dest)

    def test_wrong_field_types_rejected(self):
        for key, bad in (("schema", "1"), ("source_sha256", 123),
                         ("patched_file", ["x"]), ("patched_at", 5)):
            with self.subTest(key=key):
                m = dict(self.valid)
                m[key] = bad
                self.put_manifest(obj=m)
                with self.assertRaises(patcher.ManifestError):
                    patcher.read_manifest(self.dest)

    def test_invalid_sha_rejected(self):
        self.put_manifest(obj=dict(self.valid, patched_sha256="xyz"))
        with self.assertRaises(patcher.ManifestError):
            patcher.read_manifest(self.dest)

    def test_unsupported_schema_rejected(self):
        self.put_manifest(obj=dict(self.valid, schema=2))
        with self.assertRaises(patcher.ManifestError):
            patcher.read_manifest(self.dest)

    def test_unexpected_filename_rejected(self):
        self.put_manifest(obj=dict(self.valid, patched_file="evil.so"))
        with self.assertRaises(patcher.ManifestError):
            patcher.read_manifest(self.dest)

    def test_traversal_filename_rejected(self):
        self.put_manifest(obj=dict(self.valid, patched_file="../libQt6WaylandClient.so.6.12.1"))
        with self.assertRaises(patcher.ManifestError):
            patcher.read_manifest(self.dest)

    def test_symlinked_manifest_rejected(self):
        other = self.root / "other.json"
        other.write_text(json.dumps(self.valid))
        (self.dest / "manifest.json").symlink_to(other)
        with self.assertRaises(patcher.ManifestError):
            patcher.read_manifest(self.dest)

    def test_symlinked_patched_library_is_corrupt(self):
        outside = self.root / "outside.bin"
        outside.write_bytes(self.patched)
        self.put_manifest()
        (self.dest / "libQt6WaylandClient.so.6.12.1").symlink_to(outside)
        (self.dest / "libQt6WaylandClient.so.6").symlink_to("libQt6WaylandClient.so.6.12.1")
        self.assertEqual(patcher.dest_state(self.dest, self.meta["sha256"]), "corrupt")

    def test_missing_or_directory_target_is_corrupt(self):
        self.put_manifest()
        self.assertEqual(patcher.dest_state(self.dest, self.meta["sha256"]), "corrupt")
        (self.dest / "libQt6WaylandClient.so.6.12.1").mkdir()
        self.assertEqual(patcher.dest_state(self.dest, self.meta["sha256"]), "corrupt")

    def test_empty_and_unexpected_states(self):
        self.assertEqual(patcher.dest_state(self.dest, None), "empty")
        (self.dest / "something.txt").write_text("x")
        self.assertEqual(patcher.dest_state(self.dest, None), "unexpected")
        self.assertEqual(patcher.dest_state(self.root / "missing", None), "absent")


class MalformedElfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data, self.meta = elf_fixture.build_fixture()
        self.build = make_build(self.meta)

    def validate(self, data: bytes):
        return patcher.validate_binary(data, "fixture", supported=(self.build,))

    def mutated(self) -> bytearray:
        return bytearray(self.data)

    @staticmethod
    def sh_off(data: bytes, idx: int) -> int:
        e_shoff = struct.unpack_from("<Q", data, 0x28)[0]
        e_shentsize = struct.unpack_from("<H", data, 0x3A)[0]
        return e_shoff + idx * e_shentsize

    def set_sh(self, data: bytearray, idx: int, field_off: int, fmt: str, value) -> None:
        struct.pack_into(fmt, data, self.sh_off(data, idx) + field_off, value)

    def test_truncated_elf_header(self):
        with self.assertRaises(patcher.ValidationError):
            self.validate(self.data[:40])

    def test_truncated_file(self):
        with self.assertRaises(patcher.ValidationError):
            self.validate(self.data[:200])

    def test_section_header_offset_out_of_range(self):
        d = self.mutated()
        struct.pack_into("<Q", d, 0x28, 0x7FFFFFFF)
        with self.assertRaises(patcher.ValidationError) as cm:
            self.validate(bytes(d))
        self.assertIn("section headers out of range", str(cm.exception))

    def test_program_header_range_out_of_range(self):
        d = self.mutated()
        struct.pack_into("<Q", d, 0x20, 0x7FFFFFFF)
        with self.assertRaises(patcher.ValidationError) as cm:
            self.validate(bytes(d))
        self.assertIn("program headers out of range", str(cm.exception))

    def test_section_extends_beyond_eof(self):
        d = self.mutated()
        self.set_sh(d, 3, 32, "<Q", 0x7FFFFFFF)  # .dynsym sh_size
        with self.assertRaises(patcher.ValidationError) as cm:
            self.validate(bytes(d))
        self.assertIn("extends beyond end of file", str(cm.exception))

    def test_invalid_dynsym_entry_size(self):
        d = self.mutated()
        self.set_sh(d, 3, 56, "<Q", 8)  # .dynsym sh_entsize
        with self.assertRaises(patcher.ValidationError) as cm:
            patcher.Elf64(bytes(d), "fixture").dynamic_symbols()
        self.assertIn(".dynsym entry size", str(cm.exception))
        with self.assertRaises(patcher.ValidationError):
            self.validate(bytes(d))

    def test_string_table_offset_out_of_range(self):
        d = self.mutated()
        dynsym_off = struct.unpack_from("<Q", d, self.sh_off(d, 3) + 24)[0]
        # updateScale symbol is entry 2; st_name is the first uint32
        struct.pack_into("<I", d, dynsym_off + 2 * 24, 0xFFFFFF)
        with self.assertRaises(patcher.ValidationError) as cm:
            patcher.Elf64(bytes(d), "fixture").dynamic_symbols()
        self.assertIn("string offset out of range", str(cm.exception))

    def test_relocation_symbol_index_out_of_range(self):
        d = self.mutated()
        rela_off = struct.unpack_from("<Q", d, self.sh_off(d, 4) + 24)[0]
        struct.pack_into("<Q", d, rela_off + 8, (9999 << 32) | 7)
        with self.assertRaises(patcher.ValidationError) as cm:
            patcher.Elf64(bytes(d), "fixture").plt_stub_for(patcher.SET_SCALE_SYMBOL)
        self.assertIn("out-of-range symbol index", str(cm.exception))

    def test_invalid_rela_entry_size(self):
        d = self.mutated()
        self.set_sh(d, 4, 56, "<Q", 8)  # .rela.plt sh_entsize
        with self.assertRaises(patcher.ValidationError):
            patcher.Elf64(bytes(d), "fixture").plt_stub_for(patcher.SET_SCALE_SYMBOL)

    def test_malformed_dynamic_section(self):
        d = self.mutated()
        self.set_sh(d, 5, 32, "<Q", 10)  # .dynamic sh_size not a multiple of 16
        with self.assertRaises(patcher.ValidationError) as cm:
            patcher.Elf64(bytes(d), "fixture").soname()
        self.assertIn("malformed .dynamic", str(cm.exception))

    def test_dynamic_soname_out_of_range(self):
        d = self.mutated()
        dyn_off = struct.unpack_from("<Q", d, self.sh_off(d, 5) + 24)[0]
        struct.pack_into("<Q", d, dyn_off + 8, 0xFFFFFF)  # DT_SONAME string offset
        with self.assertRaises(patcher.ValidationError) as cm:
            patcher.Elf64(bytes(d), "fixture").soname()
        self.assertIn("string offset out of range", str(cm.exception))

    def test_malformed_build_id_note(self):
        d = self.mutated()
        note_off = struct.unpack_from("<Q", d, self.sh_off(d, 1) + 24)[0]
        struct.pack_into("<I", d, note_off, 0xFFFFFF)  # namesz beyond section
        with self.assertRaises(patcher.ValidationError) as cm:
            patcher.Elf64(bytes(d), "fixture").build_id()
        self.assertIn("malformed build ID note", str(cm.exception))

    def test_mutations_fail_cleanly(self):
        import random
        rng = random.Random(1234)
        for _ in range(300):
            d = bytearray(self.data)
            for _ in range(rng.randint(1, 4)):
                d[rng.randrange(len(d))] = rng.randrange(256)
            try:
                self.validate(bytes(d))
            except patcher.ValidationError:
                pass


class ManifestOwnershipTests(unittest.TestCase):
    """Manifest build fields must match a pinned SUPPORTED_BUILDS record."""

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
        patch_supported(self, self.build)
        self.dest = self.root / "dest"
        code = patcher.install(self.src, self.dest, supported=(self.build,),
                               rpm_lookup=lambda _n: None, out=lambda _s: None)
        self.assertEqual(code, 0)
        self.manifest_path = self.dest / "manifest.json"
        self.patched_name = self.src.name

    def tamper(self, **changes) -> None:
        m = json.loads(self.manifest_path.read_text())
        m.update(changes)
        self.manifest_path.write_text(json.dumps(m))

    def assertRefused(self) -> None:
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue((self.dest / self.patched_name).exists())
        self.assertTrue(self.manifest_path.exists())

    def test_genuine_install_rolls_back_and_keeps_unrelated(self):
        (self.dest / "notes.txt").write_text("unrelated")
        removed = patcher.rollback(self.dest)
        self.assertIn(self.patched_name, removed)
        self.assertIn("manifest.json", removed)
        self.assertFalse(self.manifest_path.exists())
        self.assertTrue((self.dest / "notes.txt").exists())

    def test_repointed_hash_to_unrelated_file_refused(self):
        import hashlib as _hashlib
        unrelated = self.dest / "libQt6WaylandClient.so.6.99.9"
        unrelated.write_bytes(b"unrelated file")
        self.tamper(patched_file=unrelated.name,
                    patched_sha256=_hashlib.sha256(b"unrelated file").hexdigest())
        with self.assertRaises(patcher.StateError):
            patcher.rollback(self.dest)
        self.assertTrue(unrelated.exists())
        self.assertTrue((self.dest / self.patched_name).exists())

    def test_changed_patched_hash_refused(self):
        self.tamper(patched_sha256="1" * 64)
        self.assertRefused()

    def test_forged_build_name_refused(self):
        self.tamper(build="Forged Build 9.9.9")
        self.assertRefused()

    def test_changed_source_hash_refused(self):
        self.tamper(source_sha256="2" * 64)
        self.assertRefused()

    def test_changed_build_id_refused(self):
        self.tamper(source_build_id="3" * 40)
        self.assertRefused()

    def test_patched_filename_of_another_build_refused(self):
        import dataclasses
        other = dataclasses.replace(self.build, name="other build",
                                    library_filename="libQt6WaylandClient.so.6.13.0")
        patcher.SUPPORTED_BUILDS = (self.build, other)
        self.tamper(patched_file=other.library_filename)
        self.assertRefused()

    def test_modified_manifest_marked_corrupt(self):
        self.tamper(build="Forged Build 9.9.9")
        self.assertEqual(patcher.dest_state(self.dest, self.meta["sha256"]), "corrupt")
        code = patcher.install(self.src, self.dest, supported=(self.build,),
                               rpm_lookup=lambda _n: None, out=lambda _s: None)
        self.assertEqual(code, 2)
        self.assertTrue((self.dest / self.patched_name).exists())

    def test_unknown_build_record_not_accepted(self):
        self.tamper(build="unknown", source_sha256=self.meta["sha256"])
        self.assertRefused()


if __name__ == "__main__":
    unittest.main()
