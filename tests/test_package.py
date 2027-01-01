"""Round-trip synthetic jobs through the same packaging and release checks as CI."""

import io
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import elf, hardware, license_audit, linux_smoke, package, quality, sources, verify

if __package__:
    from .test_verify import features
else:
    from test_verify import features


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((data if isinstance(data, str) else json.dumps(data)).encode())


class PackageTest(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.base = Path(root.name)
        self.source = self.base / "source"
        self.jobs = self.base / "jobs"
        self.out = self.base / "release"
        self.plan = {
            "version": "9.1", "revision": 2, "tag": "v9.1-r2", "previous": "v9.1-r1",
            "repository": "example/essentials", "commit": "b" * 40, "change": "revision",
            "run_id": 82, "source_attempt": 2,
            "notes": "Rebuild with x265", "dependency_changes": ["x265 4.1 → 4.2"],
            "targets": sorted(package.TARGETS),
        }
        sources.snapshot(self.source / "project")
        archive = self.source / "archives"
        archive.mkdir()

        def component(name, version):
            path = archive / f"{name}.tar.xz"
            with tarfile.open(path, "w:xz", preset=0) as out:
                for filename, text in [("COPYING", f"Copyright 2026 {name}"),
                                       ("src/main.c", f"/* Copyright 2025 {name} */\nint example(void);\n")]:
                    data = text.encode()
                    info = tarfile.TarInfo(f"{name}/{filename}")
                    info.size = len(data)
                    out.addfile(info, io.BytesIO(data))
            return {"name": name, "version": version, "file": path.name,
                    "license": "GPL-3.0-or-later", "notices": ["COPYING"], "sha256": package.digest(path)}

        ffmpeg = component("ffmpeg", "9.1")
        signature = archive / "ffmpeg.tar.xz.asc"
        write(signature, "signature")
        ffmpeg["signature_sha256"] = package.digest(signature)
        x265 = component("x265", "4.2")
        self.inputs = {"ffmpeg": ffmpeg, "dependencies": [x265]}
        self.enterContext(patch.object(sources, "selected", return_value=[x265]))
        self.enterContext(patch.object(sources, "FFMPEG_NOTICES", ["COPYING"]))
        config = license_audit.config
        rules = {name: dict(include="src/", scope="test library") for name in ("ffmpeg", "x265")}
        self.enterContext(patch.object(license_audit, "config",
                                       side_effect=lambda key: rules if key == "notice-rules.json" else config(key)))

    def prepare(self, target):
        if "license_audit" not in self.inputs:
            index, materials = license_audit.collect(self.source / "archives", self.inputs, self.plan["targets"])
            self.inputs["license_audit"] = index
            write(self.source / "dependencies.json", self.inputs)
            for name, data in materials.items():
                path = self.source / "licenses" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        write(self.source / "release.json", self.plan)
        arch = target.split("-")[1]
        binaries = {}
        for name in ("ffmpeg", "ffprobe"):
            path = self.base / "bin" / (name + (".exe" if target.startswith("windows-") else ""))
            write(path, f"{target} : {name}")
            binaries[name] = {"bytes": path.stat().st_size, "sha256": package.digest(path)}
            if target.startswith("linux-"):
                machine, loader = elf.ABI[arch]
                binaries[name].update(dependencies=["libc.so.6"], elf=dict(
                    machine=machine, interpreter=loader, needed=["libc.so.6"],
                    glibc=["GLIBC_2.35"], rpath=False, runpath=False))
        report = self.base / "reports"
        common = {"target": target, "version": self.plan["version"]}
        inputs = package.read(self.source / "dependencies.json")
        deps = inputs["dependencies"]
        data = features(target)
        data["cpu"] = {"runtime_cpudetect": True, "compiled": list(verify.CPU_FEATURES[arch])}
        write(report / "build.json", dict(common, commit=self.plan["commit"], tag=self.plan["tag"],
                                         ffmpeg_sha256=inputs["ffmpeg"]["sha256"], x265_depths=[8, 10],
                                         dependencies={d["name"]: d["sha256"] for d in deps
                                                       if sources.applies(d, target)},
                                         configure=data["configuration"].split(), tools={"cc": "clang"}))
        write(report / "features.json", dict(common, binaries=binaries, **data))
        checks = [{"id": k, "status": "passed"} for k in verify.checks_for(target)]
        for entry in checks:
            if entry["id"] in linux_smoke.IMAGES:
                image, distro, version, glibc = linux_smoke.IMAGES[entry["id"]]
                entry["metrics"] = dict(image=image, image_id="sha256:" + "b" * 64, system=f"{distro} {version}",
                                        glibc=glibc, machine=linux_smoke.MACHINES[arch], frames=5, samples=48000,
                                        video="h264", audio="aac", width=96, height=64)
        optional = hardware.probe(self.base / "bin/ffmpeg", target, data, report, execute=False)
        for row in optional:
            _, backend, action = row["id"].split(".")
            row["category"] = "environment"
            if hardware.device_args(backend):
                row.update(runtime="unavailable", stage="init", reason="No device found")
            elif backend == "audiotoolbox":
                row.update(runtime="ready", stage="verify", status="passed", category="passed",
                           metrics={"pcm_bytes": 24000})
                row.pop("reason")
            else:
                message = {"mf": "No matching hardware MFT", "amf": "DLL amfrt64.dll failed to open",
                           "v4l2m2m": "Could not find a valid device"}[backend]
                row.update(runtime="unavailable", stage=hardware.operation(action), reason=message)
        optional.extend(quality.limitations())
        write(report / "tests.json", dict(common, status="passed", checks=checks,
                                          optional=optional, **verify.report_totals(checks, optional)))
        for file in package.REPORT_FILES.difference(package.REPORTS):
            write(report / file, "synthetic test")
        return target, self.base / "bin", report, self.source, self.jobs

    def build(self):
        for target in self.plan["targets"]:
            package.binary(*self.prepare(target))

    def assemble(self):
        return package.assemble(self.jobs, self.source, self.out)

    def test_private_reports_do_not_enter_artifacts(self):
        args = self.prepare("linux-x64")
        write(self.base / "reports/previews/000001.png", "personal")
        with self.assertRaisesRegex(ValueError, "unexpected or missing report files"):
            package.binary(*args)

    def test_private_files_cannot_hide_in_licenses(self):
        args = self.prepare("windows-arm64")
        write(self.source / "licenses/project/portrait.jpg", "personal")
        with self.assertRaisesRegex(ValueError, "Unexpected files in license"):
            package.binary(*args)

    def test_extra_media_in_source_is_rejected(self):
        self.plan["targets"] = ["linux-x64"]
        self.build()
        write(self.source / "project/.work/album/1.mov", "personal")
        with self.assertRaisesRegex(ValueError, "Unexpected file in source"):
            self.assemble()

    def test_full_release(self):
        self.plan["previous_sizes"] = {"linux-arm64": 100000}
        self.build()
        manifest = self.assemble()
        self.assertEqual(package.validate(self.out), manifest)
        self.assertEqual(package.hardware_confirmation(manifest), "")
        self.assertNotIn("hardware_review", package.build_summary(manifest))
        self.assertEqual(len(manifest["assets"]), 9)
        self.assertEqual(len((self.out / "SHA256SUMS").read_bytes().splitlines()), 11)
        self.assertEqual(manifest["sources"], "ffmpeg-9.1-r2-source.tar.xz")
        windows = manifest["results"]["windows-x64"]
        self.assertEqual(windows["counts"]["core"]["passed"], len(verify.CHECKS))
        self.assertEqual(windows["counts"]["coverage"]["uncovered"], 3)
        self.assertEqual(windows["hardware_summary"]["counts"]["environment"], 25)
        groups = windows["hardware_summary"]["groups"]
        self.assertEqual(len(groups), 10)
        self.assertEqual(sum(len(group["ids"]) for group in groups), 25)
        self.assertTrue(any(group["stage"] == "init" and len(group["ids"]) == 7 for group in groups))
        self.assertFalse(any("reason" in group for group in groups))
        self.assertEqual(windows["device_tests"]["nvenc.encode"], "skipped")
        self.assertNotIn("nvenc.encode", manifest["results"]["windows-arm64"]["device_tests"])
        linux = manifest["results"]["linux-x64"]
        self.assertEqual(linux["checks"], len(verify.CHECKS) + 2)
        self.assertEqual(linux["device_tests"]["qsv.scale"], "skipped")
        self.assertEqual(linux["device_tests"]["vaapi.decode"], "skipped")
        self.assertEqual(manifest["results"]["linux-arm64"]["device_tests"]["cuda.scale"], "skipped")
        review = (self.out / "RELEASE.md").read_text(encoding="utf-8")
        self.assertIn("FFmpeg 9.1 · 发行序号 r2", review)
        self.assertIn("32/32", review)
        self.assertIn("云端硬件验证", review)
        self.assertIn("环境不满足", review)
        self.assertIn("组涉及", review)
        self.assertNotIn("No device found", review)
        for asset in [*manifest["assets"], "SHA256SUMS", "manifest.json"]:
            self.assertIn(package.url(manifest, asset), review)
        self.assertIn("x265 4.1 → 4.2", review)
        self.assertIn("MiB (-", review)
        self.assertIn("Independent JPEG Group", review)
        self.assertIn("/blob/" + self.plan["commit"] + "/docs/licenses.md", review)
        self.assertIn("许可变化需复核", package.build_summary(manifest))
        self.assertNotIn("需复核", review)
        self.assertNotIn("工具链记录", review)
        self.assertFalse(any(warning in review for warning in package.license_warnings(manifest)))
        self.assertEqual(windows["runtime_license"]["status"], "review")
        self.assertEqual(manifest["results"]["macos-x64"]["runtime_license"]["status"], "not_applicable")
        notice = (self.jobs / "linux-arm64/SOURCE.txt").read_text()
        self.assertIn("https://github.com/example/essentials/actions/runs/82", notice)
        self.assertIn("source-2 (source.tar) and runtimes-2 (runtimes.tar)", notice)
        self.assertIn("candidate-v9.1-r2", notice)
        self.assertIn(package.url(manifest, manifest["sources"]), notice)
        summary = package.build_summary(manifest)
        self.assertIn(manifest["sources"], summary)
        self.assertIn("runtimes-2", summary)
        self.assertNotIn("releases/download", summary)
        archive = self.out / "ffmpeg-9.1-r2-linux-arm64.tar.xz"
        with tarfile.open(archive) as tar:
            self.assertEqual(tar.getmember("ffmpeg-9.1-r2-linux-arm64/bin/ffmpeg").mode, 0o755)
        (self.out / "SHA256SUMS").write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            package.validate(self.out)

    def test_partial_never_publishable(self):
        self.plan["targets"] = ["windows-arm64"]
        self.build()
        manifest = self.assemble()
        self.assertFalse(manifest["complete"])
        source = manifest["sources"]
        self.assertEqual(source, "ffmpeg-9.1-r2-source.tar.xz")
        self.assertEqual(manifest["assets"][source]["sha256"], package.digest(self.out / source))
        self.assertIn(source, (self.out / "SHA256SUMS").read_text())
        self.assertIn(source, package.review(manifest))
        self.assertIn("尚未完成六个目标", package.review(manifest))
        self.assertNotIn("releases/download", json.dumps(manifest["assets"]))
        self.assertNotIn("releases/download", package.review(manifest))
        notice = (self.jobs / "windows-arm64/SOURCE.txt").read_text()
        for text in ("Single-platform", "compatibility testing", "same open source licenses",
                     "GPL-3.0-or-later", "preview-v9.1-r2", "source-2", "runtimes-2", source):
            self.assertIn(text, notice)
        self.assertNotIn("releases/download", notice)
        with self.assertRaisesRegex(ValueError, "partial"):
            package.validate(self.out)
        with self.assertRaisesRegex(ValueError, "another build"):
            package.audit(self.out, dict(self.plan, source_attempt=1))
        (self.out / source).unlink()
        with self.assertRaises(FileNotFoundError):
            package.audit(self.out, self.plan)

    def test_matched_licenses_show_pass_only_in_maintainer_summary(self):
        self.plan.update(targets=["macos-arm64"], tag="v9.1-r1", revision=1, change="initial", previous="")
        self.build()
        manifest = self.assemble()
        index = manifest["dependencies"]["license_audit"]
        for component in index["components"].values():
            component["status"] = "passed"
            component.pop("reason", None)
        index.update(status="passed", removed_components=[], build_inputs={"status": "passed"})
        self.assertFalse(package.license_warnings(manifest))
        self.assertIn("许可检查通过", package.build_summary(manifest))
        self.assertNotIn("许可检查通过", package.review(manifest))
        self.assertNotIn("许可变化需复核", package.build_summary(manifest))

    def test_output_failure_cannot_be_relabeled_after_recomputing_totals(self):
        args = self.prepare("windows-x64")
        path = self.base / "reports/tests.json"
        data = package.read(path)
        row = next(r for r in data["optional"] if r["id"] == "hw.mf.encode_av1")
        row.update(status="failed", stage="verify", runtime="ready", reason="moov atom not found",
                   category="capability")
        data.update(verify.report_totals(data["checks"], data["optional"]))
        write(path, data)
        with self.assertRaisesRegex(ValueError, "classification"):
            package.binary(*args)

    def test_linux_dependency_or_runtime_regression_blocks_package(self):
        args = self.prepare("linux-arm64")
        path = self.base / "reports/features.json"
        original = path.read_bytes()
        for tool in ("ffmpeg", "ffprobe"):
            info = json.loads(original)
            info["binaries"][tool]["elf"]["needed"].append("libva.so.2")
            write(path, info)
            with self.subTest(tool=tool), self.assertRaisesRegex(ValueError, "ELF dependencies"):
                package.binary(*args)
        path.write_bytes(original)
        path = self.base / "reports/tests.json"
        original = path.read_bytes()
        for key in linux_smoke.CHECKS:
            info = json.loads(original)
            row = next(c for c in info["checks"] if c["id"] == key)
            row["metrics"]["frames"] = 1
            write(path, info)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "CPU compatibility"):
                package.binary(*args)
            row["status"] = "skipped"
            write(path, info)
            with self.assertRaisesRegex(ValueError, "tests incomplete"):
                package.binary(*args)

    def test_linux_device_failure_requires_review_but_no_driver_does_not(self):
        self.plan["targets"] = ["linux-x64"]
        args = self.prepare("linux-x64")
        path = self.base / "reports/tests.json"
        info = package.read(path)
        row = next(r for r in info["optional"] if r["id"] == "hw.vaapi.scale")
        row.update(runtime="ready", stage="scale", status="failed", category="runtime", reason="invalid surface")
        info.update(verify.report_totals(info["checks"], info["optional"]))
        write(path, info)
        package.binary(*args)
        manifest = self.assemble()
        self.assertEqual(package.hardware_failures(manifest), {"linux-x64": ["vaapi.scale"]})
        self.assertTrue(package.hardware_confirmation(manifest))

    def test_size_regression(self):
        self.plan["targets"] = ["windows-arm64"]
        self.plan["previous_sizes"] = {"windows-arm64": 100}
        self.build()
        with self.assertRaisesRegex(ValueError, "archive size increased"):
            self.assemble()

    def test_source_notice_tampering(self):
        self.build()
        write(self.jobs / "macos-arm64/SOURCE.txt", "wrong version")
        with self.assertRaisesRegex(ValueError, "incorrect source notice"):
            self.assemble()

    def test_binary_changed_after_tests(self):
        args = self.prepare("linux-x64")
        write(self.base / "bin/ffmpeg", "wrong binary")
        with self.assertRaisesRegex(ValueError, "tested binary changed"):
            package.binary(*args)

    def test_failed_single_check_blocks_package(self):
        args = self.prepare("macos-x64")
        path = self.base / "reports/tests.json"
        result = package.read(path)
        result["checks"][0]["status"] = "failed"
        write(path, result)
        with self.assertRaisesRegex(ValueError, "tests incomplete"):
            package.binary(*args)

    def test_mismatched_metadata_blocks_release(self):
        self.build()
        path = self.jobs / "windows-x64/build.json"
        write(path, dict(package.read(path), commit="c" * 40))
        with self.assertRaisesRegex(ValueError, "inconsistent build"):
            self.assemble()

    def test_missing_media_test_blocks_package(self):
        args = self.prepare("macos-x64")
        path = self.base / "reports/tests.json"
        info = package.read(path)
        info["checks"].pop()
        write(path, info)
        with self.assertRaisesRegex(ValueError, "tests incomplete"):
            package.binary(*args)

    def test_skipping_required_public_or_synthetic_inputs_blocks_release(self):
        args = self.prepare("windows-x64")
        path = self.base / "reports/tests.json"
        original = path.read_bytes()
        for key in ("public.files", "images"):
            info = json.loads(original)
            row = next(c for c in info["checks"] if c["id"] == key)
            row.update(status="skipped", reason="no fixture")
            info.update(verify.report_totals(info["checks"], info["optional"]))
            write(path, info)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "tests incomplete"):
                package.binary(*args)

    def test_optional_failure_remains_visible_for_review(self):
        for target in self.plan["targets"]:
            if target != "windows-x64":
                package.binary(*self.prepare(target))
        args = self.prepare("windows-x64")
        path = self.base / "reports/tests.json"
        info = package.read(path)
        row = next(r for r in info["optional"] if r["id"] == "hw.nvenc.encode")
        row.update(runtime="ready", stage="verify", status="failed", category="output", reason="incorrect output")
        info.update(verify.report_totals(info["checks"], info["optional"]))
        write(path, info)
        package.binary(*args)
        summary = self.base / "summary.md"
        manifest = package.assemble(self.jobs, self.source, self.out, summary)
        self.assertEqual(package.validate(self.out), manifest)
        result = manifest["results"]["windows-x64"]
        code = package.hardware_confirmation(manifest)
        self.assertTrue(code)
        self.assertIn(code, summary.read_text(encoding="utf-8"))
        self.assertNotIn(code, (self.out / "RELEASE.md").read_text(encoding="utf-8"))
        self.assertEqual(result["device_tests"]["nvenc.encode"], "failed")
        self.assertEqual(result["device_categories"]["nvenc.encode"], "output")
        release = (self.out / "RELEASE.md").read_text(encoding="utf-8")
        for text in ("输出异常", "av1_mf", "libaom-av1", "av1_nvenc", "scale_d3d11",
                     "-bf 0", "/blob/" + self.plan["commit"] + "/docs/known-issues.md"):
            self.assertIn(text, release)
        self.assertNotIn("incorrect output", release)
        self.assertEqual(result["counts"]["core"]["failed"], 0)
        self.assertEqual(result["hardware_summary"]["counts"]["output"], 1)
        self.assertIn("nvenc.encode", (self.out / "RELEASE.md").read_text(encoding="utf-8"))

    def test_missing_cpu_or_wrong_encoder_evidence_blocks_packaging(self):
        self.prepare("windows-x64")
        reports = self.base / "reports"
        documents = {"windows-x64/" + name: package.read(reports / name) for name in package.REPORTS}
        cpu = documents["windows-x64/features.json"]["cpu"]
        cpu["runtime_cpudetect"] = False
        with self.assertRaisesRegex(ValueError, "CPU optimization"):
            package.reports_for(self.plan, "windows-x64", documents)
        cpu["runtime_cpudetect"] = True
        tests = documents["windows-x64/tests.json"]
        row = next(r for r in tests["optional"] if r["id"] == "hw.mf.encode_av1")
        row.update(runtime="ready", stage="verify", status="passed", category="passed")
        tests.update(verify.report_totals(tests["checks"], tests["optional"]))
        valid = dict(container="mp4", codec="av1", frames=12, size=[1280, 720], luma_mae=0.5)
        for change in (dict(codec="hevc"), dict(frames=11), dict(size=[720, 1280]), dict(container="ivf"),
                       dict(luma_mae=13), dict(luma_mae=float("nan"))):
            row["metrics"] = dict(valid, **change)
            with self.assertRaisesRegex(ValueError, "without evidence"):
                package.reports_for(self.plan, "windows-x64", documents)
        row["metrics"] = valid
        package.reports_for(self.plan, "windows-x64", documents)

    def test_optional_coverage_must_be_complete_and_backed_by_evidence(self):
        args = self.prepare("windows-x64")
        path = self.base / "reports/tests.json"
        original = path.read_bytes()
        for change, error in [
            (lambda rows: rows.pop(), "coverage missing"),
            (lambda rows: rows.append(rows[0]), "coverage missing"),
            (lambda rows: rows[0].update(compiled=False), "invalid device"),
            (lambda rows: rows[0].update(status="uncovered"), "invalid device"),
            (lambda rows: rows[0].update(status="manual"), "invalid device"),
            (lambda rows: rows[0].update(runtime="ready"), "cannot skip"),
            (lambda rows: rows[0].update(stage="disabled"), "cannot skip"),
            (lambda rows: rows[0].update(reason="Output texture creation failed"), "cannot skip"),
            (lambda rows: rows[0].update(status="passed", runtime="ready"), "without evidence"),
            (lambda rows: rows[0].update(reason=""), "unexplained"),
            (lambda rows: rows[-1].update(status="passed"), "incorrect scope"),
        ]:
            info = json.loads(original)
            change(info["optional"])
            info.update(verify.report_totals(info["checks"], info["optional"]))
            write(path, info)
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                package.binary(*args)
        info = json.loads(original)
        info["counts"]["core"]["passed"] += 1
        write(path, info)
        with self.assertRaisesRegex(ValueError, "totals mismatch"):
            package.binary(*args)
        for key in ("counts", "groups"):
            info = json.loads(original)
            info["hardware_summary"][key].clear()
            write(path, info)
            with self.assertRaisesRegex(ValueError, "totals mismatch"):
                package.binary(*args)

    def test_configuration_and_multilib_required_even_if_media_checks_passed(self):
        args = self.prepare("windows-x64")
        path = self.base / "reports/build.json"
        info = package.read(path)
        write(path, dict(info, x265_depths=[8]))
        with self.assertRaisesRegex(ValueError, "missing x265 multilib"):
            package.binary(*args)
        for flag in ("--enable-nonfree", "--enable-libfdk-aac", "--enable-cuda-nvcc"):
            write(path, dict(info, configure=info["configure"] + [flag]))
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "invalid configuration"):
                package.binary(*args)

    def test_wrong_dependency_version_blocks_release(self):
        self.build()
        path = self.jobs / "macos-arm64/build.json"
        write(path, dict(package.read(path), dependencies={"x265": "wrong"}))
        with self.assertRaisesRegex(ValueError, "dependency hashes"):
            self.assemble()

    def test_licenses_checked(self):
        self.plan["targets"] = ["linux-arm64"]
        args = self.prepare("linux-arm64")
        (self.source / "licenses/x265/COPYING").unlink()
        with self.assertRaisesRegex(ValueError, "missing license"):
            package.binary(*args)

    def test_each_notice_is_required(self):
        self.plan["targets"] = ["linux-arm64"]
        args = self.prepare("linux-arm64")
        path = self.source / "dependencies.json"
        data = package.read(path)
        data["dependencies"][0]["notices"].append("runtime/LICENSE.txt")
        write(path, data)
        with self.assertRaisesRegex(ValueError, "missing notice runtime/LICENSE.txt"):
            package.binary(*args)

    def test_rewritten_licenses_and_matching_manifest_fail_source_recheck(self):
        self.prepare("linux-arm64")
        name = "x265/" + license_audit.SUPPLEMENT
        altered = self.source / "licenses" / name
        write(altered, "truncated")
        index = self.inputs["license_audit"]
        index["files"][name] = package.digest(altered)
        (self.source / "licenses" / license_audit.INDEX).write_bytes(license_audit.encode(index))
        write(self.source / "dependencies.json", self.inputs)
        self.build()
        with self.assertRaisesRegex(ValueError, "License evidence does not match archived source"):
            self.assemble()

    def test_source_checked(self):
        self.build()
        write(self.source / "archives/x265.tar.xz", "altered")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.assemble()

    def test_binary_package_swapped(self):
        self.build()
        archive = self.jobs / "ffmpeg-9.1-r2-windows-arm64.zip"
        archive.write_bytes((self.jobs / "ffmpeg-9.1-r2-windows-x64.zip").read_bytes())
        with self.assertRaisesRegex(ValueError, "unexpected path"):
            self.assemble()
