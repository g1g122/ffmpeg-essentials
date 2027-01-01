"""Offline coverage tests for license discovery and review decisions."""
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import license_audit as audit, sources


class LicenseAudit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.archive = self.root / "test.tar"
        self.header = b"/* Copyright 2019 A */\n/* Permission granted.\n * NO WARRANTY. */"
        self.files = {
            "COPYING": b"Copyright 1995 A",
            "src/a.c": self.header + b"\nvoid foo(void);",
            "src/b.c": self.header,
            "src/c.h": self.header.replace(b"2019", b"2020"),
            "src/other.inc": b"int n;\n// Copyright 1993 B\n// terms and conditions\n",
            "src/asm.S": b"; Copyright 1989 C\n; All rights reserved\n",
            "src/lib/NOTICE.old": b"independent grant",
            "src/examples/COPYING": b"example only",
            "COPYRIGHT.txt": b"top level",
        }
        self.rule = dict(include="src/", scope="library", required={
            "src/a.c": ["2019 A", "Permission granted", "NO WARRANTY"]})
        self.dep = dict(file=self.archive.name, notices=["COPYING"], license="MIT", version="1.0")
        self.targets = ["macos-arm64"]
        self.repack()

    def repack(self):
        with tarfile.open(self.archive, "w") as out:
            for name, data in self.files.items():
                item = tarfile.TarInfo("test/" + name)
                item.size = len(data)
                out.addfile(item, io.BytesIO(data))
        self.dep["sha256"] = audit.sha(self.archive.read_bytes())

    def scan(self):
        return audit.scan(self.archive, "ffmpeg", self.dep, self.rule)

    def collect(self, baseline):
        config = audit.config
        rules = {"ffmpeg": self.rule, "llvm": dict(include="libcxx/")}
        with patch.object(audit, "config", side_effect=lambda k: rules if k == "notice-rules.json" else config(k)):
            deps = dict(ffmpeg=self.dep, dependencies=[])
            return audit.collect(self.root, deps, self.targets, baseline=baseline)

    def baseline(self):
        index, _ = self.collect({})
        return dict(components={"ffmpeg": index["components"]["ffmpeg"]["fingerprint"]},
                    fixed=audit.fingerprints(audit.fixed_materials(self.targets)),
                    build_inputs=audit.build_inputs())

    def test_discover_and_group_only_byte_identical_notices(self):
        files, inventory = self.scan()
        body = files[audit.SUPPLEMENT]
        self.assertEqual(files["COPYING"], self.files["COPYING"])
        self.assertEqual(body.count(self.header), 1)
        self.assertIn(b"src/a.c:1\nsrc/b.c:1\n" + self.header, body)
        self.assertIn(self.files["src/c.h"], body)
        self.assertIn(b"src/other.inc:2\n// Copyright 1993 B\n// terms and conditions", body)
        self.assertIn(b"src/asm.S:1\n; Copyright 1989 C", body)
        self.assertIn(b"independent grant", body)
        self.assertEqual(inventory["discovered"], ["COPYRIGHT.txt", "src/lib/NOTICE.old"])
        self.assertEqual(inventory["excluded_documents"], 1)
        self.assertNotIn(b"example only", body)
        self.files = dict(reversed(self.files.items()))
        self.repack()
        self.assertEqual(self.scan(), (files, inventory))

    def test_critical_grant_credit_and_disclaimer_checked_separately(self):
        for term in self.rule["required"]["src/a.c"]:
            self.files["src/a.c"] = self.header.replace(term.encode(), b"")
            self.repack()
            with self.subTest(term=term), self.assertRaisesRegex(ValueError, r"\[missing\].*required text"):
                self.scan()

    def test_embedded_strings_and_explicit_nonstandard_names(self):
        self.files.update({"src/credits.c": b'int foo;\n"Author A"\n"No warranty";\nint bar;',
                           "src/a/README": b"first license", "src/b/README": b"second license"})
        self.repack()
        self.rule["strings"] = {"src/credits.c": ['"Author', 'warranty";']}
        self.dep["notices"].extend(["src/a/README", "src/b/README"])
        files, _ = self.scan()
        self.assertIn(b'src/credits.c:2\n"Author A"\n"No warranty";', files[audit.SUPPLEMENT])
        self.assertNotIn(b"int bar", files[audit.SUPPLEMENT])
        self.assertNotEqual(files["src/a/README"], files["src/b/README"])
        self.files["src/credits.c"] = b"int foo;"
        self.repack()
        with self.assertRaisesRegex(ValueError, "embedded credit"):
            self.scan()

    def test_non_license_updates_and_shifted_lines_pass(self):
        baseline = self.baseline()
        self.dep["version"] = "1.1"
        self.files["src/other.inc"] = b"int added;\n" + self.files["src/other.inc"]
        self.files["unknown/data.bin"] = b"other data"
        self.repack()
        index, files = self.collect(baseline)
        entry = index["components"]["ffmpeg"]
        self.assertEqual(index["status"], "passed")
        self.assertEqual(entry["status"], "passed")
        self.assertNotIn("reason", entry)
        self.assertNotIn("previous", entry)
        self.assertEqual(entry["fingerprint"]["version"], "1.1")
        self.assertEqual(entry["fingerprint"]["archive"], self.dep["sha256"])
        self.assertIn(b"src/other.inc:3", files["ffmpeg/" + audit.SUPPLEMENT])
        audit.check_materials(index, audit.fingerprints(files))

    def test_unlisted_additions_deletions_and_moves_require_review(self):
        baseline = self.baseline()
        for name in ("src/extra.c", "src/other.inc", "src/new/location.c", "src/lib/LICENSE.txt"):
            with self.subTest(name=name), patch.dict(self.files):
                if name in self.files:
                    del self.files[name]
                else:
                    self.files[name] = self.files.pop("src/b.c") if "location" in name else b"/* Copyright X */"
                self.repack()
                index, _ = self.collect(baseline)
                self.assertEqual(index["status"], "review")
                entry = index["components"]["ffmpeg"]
                self.assertEqual(entry["previous"], baseline["components"]["ffmpeg"])
                self.assertTrue(entry["reason"])

    def test_changed_grants_and_coverage_require_review(self):
        baseline = self.baseline()
        for name in ("src/b.c", "COPYING", "src/lib/NOTICE.old"):
            with self.subTest(name=name), patch.dict(self.files):
                self.files[name] = b"/* Copyright 2027 B. Permission granted. No warranty. */"
                self.repack()
                index, _ = self.collect(baseline)
                self.assertEqual(index["components"]["ffmpeg"]["status"], "review")
        self.repack()
        for change in ({"license": "BSD-2-Clause"}, {"platform": "macos"}):
            with self.subTest(change=change), patch.dict(self.dep, change):
                index, _ = self.collect(baseline)
                self.assertEqual(index["components"]["ffmpeg"]["status"], "review")
        self.rule["scope"] = "description edited"
        self.assertEqual(self.collect(baseline)[0]["status"], "passed")
        self.rule["include"] = "(?:src|extra)/"
        self.assertEqual(self.collect(baseline)[0]["status"], "review")

    def test_unchanged_archive_cannot_silently_shrink_scope(self):
        baseline = self.baseline()
        self.rule["exclude"] = "src/b.c"
        with self.assertRaisesRegex(ValueError, "coverage differs"):
            self.collect(baseline)
        del self.rule["exclude"]
        self.dep["notices"] = []
        with self.assertRaisesRegex(ValueError, "coverage differs"):
            self.collect(baseline)

    def test_moved_required_notice_or_unverified_source_blocks(self):
        baseline = self.baseline()
        self.files["src/moved.c"] = self.files.pop("src/a.c")
        self.repack()
        with self.assertRaisesRegex(ValueError, "missing notice src/a.c"):
            self.collect(baseline)
        self.dep["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.collect(baseline)

    def test_reviewed_coverage_and_new_or_removed_components(self):
        baseline = self.baseline()
        index, files = self.collect(baseline)
        self.assertEqual(index["status"], "passed")
        self.assertEqual(index["not_applicable"], ["llvm"])
        self.assertNotIn("gcc/COPYING.RUNTIME", files)
        audit.check_materials(index, audit.fingerprints(files))
        for path in ("NOTICE.md", audit.INDEX, "ffmpeg/" + audit.SUPPLEMENT):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "changed content"):
                audit.check_materials(index, audit.fingerprints({**files, path: files[path][:-1]}))
        baseline["build_inputs"] = "changed"
        baseline["components"]["retired"] = {}
        index, _ = self.collect(baseline)
        self.assertEqual(index["status"], "review")
        self.assertEqual(index["build_inputs"]["status"], "review")
        self.assertEqual(index["removed_components"], ["retired"])
        baseline = self.baseline()
        baseline["components"].clear()
        index, _ = self.collect(baseline)
        self.assertEqual(index["components"]["ffmpeg"]["status"], "review")
        self.assertTrue(index["components"]["ffmpeg"]["reason"])

    def test_missing_ijg_credit_blocks_even_during_review(self):
        fixed = audit.fixed_materials(self.targets)
        fixed["NOTICE.md"] = b"General notice only"
        with patch.object(audit, "fixed_materials", return_value=fixed), self.assertRaisesRegex(ValueError, "IJG"):
            self.collect({})

    def test_reviewed_runtime_evidence_by_target(self):
        tools = audit.config("license-review.json")["tools"]
        for target in sources.RUNNERS:
            system = target.startswith("macos-")
            with self.subTest(target=target):
                self.assertEqual(audit.runtime(target, tools)["status"], "not_applicable" if system else "passed")
                if not system:
                    self.assertEqual(audit.runtime(target, {})["status"], "review")
                    changed = {key: "other version" for key in tools}
                    self.assertEqual(audit.runtime(target, changed)["status"], "review")

    def test_runtime_patch_changes_keep_original_records(self):
        clang = "clang version 23.1.8 (https://github.com/llvm/llvm-project.git " + "a" * 40 + ")"
        tools = {key: f"{key} (Ubuntu 12.3.0-1ubuntu1~22.04.5) 12.3.0" for key in ("gcc-12", "g++-12")}
        tools.update({"aarch64-w64-mingw32-clang" + suffix: clang for suffix in ("", "++")})
        self.enterContext(patch.object(audit, "config", return_value={"tools": tools}))
        for target, key, old, new_series, patch_release in (
                ("linux-x64", "g++-12", "12.3.0", "12.4.0", "12.3.1"),
                ("windows-arm64", "aarch64-w64-mingw32-clang", "23.1.8", "24.1.0", "23.1.9")):
            with self.subTest(target=target):
                patched = dict(tools)
                patched[key] = tools[key].replace(old, patch_release)
                record = audit.runtime(target, patched)
                self.assertEqual(record["status"], "passed")
                self.assertEqual(record["tools"][key], patched[key])
                for version in (tools[key].replace(old, new_series), None, "unknown " + tools[key]):
                    patched[key] = version
                    self.assertEqual(audit.runtime(target, patched)["status"], "review")
        rebuilt = {key: value.replace("22.04.5", "22.04.6") for key, value in tools.items()}
        self.assertEqual(audit.runtime("linux-arm64", rebuilt)["status"], "passed")

    def test_checked_in_notice_materials_and_pins(self):
        data = audit.config("license-review.json")
        self.assertEqual(data["fixed"], audit.fingerprints(audit.fixed_materials(sources.RUNNERS)))
        self.assertIn("ffmpeg", data["components"])
        for pin in data["components"].values():
            self.assertTrue(pin["version"])
            for field in ("archive", "files", "contents"):
                self.assertRegex(pin[field], r"^[0-9a-f]{64}$")
        self.assertRegex(data["build_inputs"], r"^[0-9a-f]{64}$")
        for key in ("src/bdf/README", "src/pcf/README"):
            self.assertIn(key, next(d["notices"] for d in sources.lock() if d["name"] == "freetype"))
        with self.assertRaisesRegex(ValueError, "new output directory"):
            audit.propose(self.root, "9.1", audit.ROOT / "config")
