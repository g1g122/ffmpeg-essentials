"""Linux release ABI tests using synthetic ELF headers and GNU readelf tables."""

import json
import platform
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import elf


HEADER = b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00"
TABLES = """
Program Headers:
  INTERP         0x000318 0x0000000000000318 0x0000000000000318 0x00001c 0x00001c R   0x1
      [Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]
Dynamic section at offset 0x2da8 contains 3 entries:
 0x0000000000000001 (NEEDED)             Shared library: [libm.so.6]
 0x0000000000000001 (NEEDED)             Shared library: [libc.so.6]
 0x0000000000000000 (NULL)               0x0
Version needs section '.gnu.version_r' contains 2 entries:
  000000: Version: 1  File: libm.so.6  Cnt: 2
  0x0010:   Name: GLIBC_2.35  Flags: none  Version: 5
  0x0020:   Name: GLIBC_2.2.5  Flags: none  Version: 4
  0x0030: Version: 1  File: libc.so.6  Cnt: 2
  0x0040:   Name: GLIBC_2.9  Flags: none  Version: 3
  0x0050:   Name: GLIBC_2.2.5  Flags: none  Version: 2
"""


class ElfTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "ffmpeg"
        self.path.write_bytes(HEADER)

    def inspect(self, tables=TABLES, arch="x64"):
        with patch("scripts.elf.subprocess.check_output", return_value=tables):
            return elf.inspect(self.path, arch)

    def test_records_required_versions_and_actual_dependencies(self):
        record = json.loads(json.dumps(self.inspect()))
        self.assertEqual(record, {
            "machine": 62, "interpreter": "/lib64/ld-linux-x86-64.so.2",
            "needed": ["libc.so.6", "libm.so.6"], "rpath": False, "runpath": False,
            "glibc": ["GLIBC_2.2.5", "GLIBC_2.9", "GLIBC_2.35"],
        })
        elf.validate(record, "x64")

    @unittest.skipUnless(platform.system() == "Linux" and platform.libc_ver()[0] == "glibc"
                         and shutil.which("cc") and shutil.which("readelf")
                         and platform.machine() in ("x86_64", "aarch64"), "requires native GNU/Linux build tools")
    def test_native_readelf_format_and_rpath(self):
        arch = {"x86_64": "x64", "aarch64": "arm64"}[platform.machine()]
        for flags in ([], ["-Wl,-rpath,/tmp/unwanted"]):
            subprocess.run(["cc", "-x", "c", "-", *flags, "-o", self.path],
                           input=b"int main(void) { return 0; }", check=True)
            if flags:
                with self.assertRaisesRegex(ValueError, "RPATH"):
                    elf.inspect(self.path, arch)
            else:
                self.assertIn("libc.so.6", elf.inspect(self.path, arch)["needed"])

    def test_one_versioned_dependency(self):
        tables = TABLES.replace("contains 2 entries:", "contains 1 entry:")
        tables = tables.split("000000: Version:")[0] + tables[tables.index("0x0030: Version:"):]
        self.assertEqual(self.inspect(tables)["glibc"], ["GLIBC_2.2.5", "GLIBC_2.9"])

    def test_arm64_and_arch_specific_loader_soname(self):
        self.path.write_bytes(HEADER[:18] + b"\xb7\x00")
        arm = TABLES.replace("/lib64/ld-linux-x86-64.so.2", "/lib/ld-linux-aarch64.so.1")
        arm = arm.replace("GLIBC_2.2.5", "GLIBC_2.17").replace("GLIBC_2.9", "GLIBC_2.34")
        record = self.inspect(arm + "(NEEDED) Shared library: [ld-linux-aarch64.so.1]", "arm64")
        self.assertEqual(record["machine"], 183)
        with self.assertRaisesRegex(ValueError, "interpreter"):
            self.inspect(TABLES, "arm64")
        with self.assertRaisesRegex(ValueError, "ld-linux-x86-64"):
            self.inspect(arm + "(NEEDED) Shared library: [ld-linux-x86-64.so.2]", "arm64")

    def test_elf_class_byte_order_and_architecture(self):
        for header in (b"", HEADER[:-1], b"MZ" + HEADER[2:], HEADER.replace(b"\x02", b"\x01"),
                       HEADER.replace(b"\x01", b"\x02"), HEADER[:18] + b"\xb7\x00"):
            self.path.write_bytes(header)
            with self.subTest(header=header), self.assertRaisesRegex(ValueError, "architecture"):
                self.inspect()

    def test_rejects_unexpected_runtime_dependencies(self):
        for name in ("libstdc++.so.6", "libgcc_s.so.1", "libX11.so.6", "libva.so.2", "libva-drm.so.2",
                     "libdrm.so.2", "libvpl.so.2", "libcuda.so.1", "libnvidia-encode.so.1",
                     "libamfrt64.so.1", "libx264.so.164", "libavcodec.so.62", "/opt/libc.so.6"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "unexpected ELF dependencies"):
                self.inspect(TABLES + f"(NEEDED) Shared library: [{name}]")

    def test_rejects_runtime_paths_and_auxiliary_libraries(self):
        for tag in ("RPATH", "RUNPATH", "AUDIT", "DEPAUDIT", "FILTER", "AUXILIARY"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                self.inspect(TABLES + f"({tag}) Library path: []")

    def test_rejects_newer_private_and_other_abis(self):
        for name in ("GLIBC_2.36", "GLIBC_2.100", "GLIBC_2.35.1", "GLIBC_PRIVATE", "GLIBC_ABI_DT_RELR",
                     "GLIBC_2.35extra", "GLIBCXX_3.4", "GCC_3.0"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                self.inspect(TABLES.replace("GLIBC_2.9", name))

    def test_incomplete_tables_fail_closed(self):
        for tables in ("There is no dynamic section in this file.", TABLES.split("Version needs")[0],
                       TABLES.split("0x0030:")[0], TABLES + "(NEEDED) Shared library: [libc.so.6]other]",
                       TABLES.split("0x0050:")[0], TABLES + "(NEEDED) <corrupt>",
                       TABLES.replace("File: libm.so.6", "File: libdrm.so.2"),
                       TABLES.replace("/lib64/ld-linux-x86-64.so.2", "/lib/ld-musl-x86_64.so.1")):
            with self.subTest(tables=tables), self.assertRaises(ValueError):
                self.inspect(tables)

    def test_revalidates_saved_evidence(self):
        record = self.inspect()
        for key in record:
            incomplete = record.copy()
            del incomplete[key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                elf.validate(incomplete, "x64")
        for change in ({"machine": 183}, {"interpreter": "/tmp/ld.so"}, {"needed": ["libm.so.6"]},
                       {"needed": ["libc.so.6", "libvpl.so.2"]}, {"needed": [None]}, {"glibc": []},
                       {"glibc": ["GLIBC_2.36"]}, {"glibc": "GLIBC_2.35"}, {"runpath": True}, {"rpath": 0}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                elf.validate(record | change, "x64")
