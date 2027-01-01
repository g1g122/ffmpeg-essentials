"""Exercise integrity and license extraction without downloading external files."""
from contextlib import redirect_stdout
import io
import hashlib
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

from scripts import record, sources


class SourceAudit(unittest.TestCase):
    def test_reject_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dependency.tar.gz"
            data = b"x" * (1024 * 1024)
            path.write_bytes(data)
            expected = hashlib.sha256(data).hexdigest()
            sources.verify(path, expected)
            path.write_bytes(data + b"tampered")
            with self.assertRaisesRegex(ValueError, "expected"):
                sources.verify(path, expected)

    def test_scrutinize_upgrades(self):
        original = sources.lock()[0]
        for change in [dict(url="http://foo"), dict(license="proprietary"), dict(notices=[]),
                       dict(mirrors="https://foo"), dict(mirrors=[original["url"]]),
                       dict(mirrors=["http://foo"]), dict(mirrors=["https:///file"]), dict(mirrors=[None]),
                       dict(notices=["../outside"]), dict(sha256="abc"), dict(file="../path.tar.gz"),
                       dict(platform="windows-x6"), dict(platform=[]), dict(platform=None),
                       dict(platform=["linux", "linux"]), dict(platform=["windows-x64", "linux-x6"]),
                       dict(platform=[["linux"]]), dict(name="amf-headers", mirrors=[], upstream_sha256="abc"),
                       dict(name="amf-headers", mirrors=["https://foo"], upstream_sha256="a" * 64)]:
            with self.subTest(change=change), patch.object(sources, "read", return_value=[dict(original, **change)]):
                with self.assertRaises(ValueError):
                    sources.lock()

    def test_zlib_only_uses_mirror_after_rejecting_primary(self):
        dep = next(d for d in sources.lock() if d["name"] == "zlib")
        dep = dict(dep, sha256=hashlib.sha256(b"verified").hexdigest())
        primary, mirror = dep["url"], dep["mirrors"][0]
        for first in (b"verified", b"unexpected", URLError("unavailable")):
            def fetch(url, path):
                if url == primary and isinstance(first, URLError):
                    raise first
                path.write_bytes(first if url == primary else b"verified")

            with self.subTest(first=first), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(sources.upstream, "download", side_effect=fetch) as get, \
                    redirect_stdout(io.StringIO()) as log:
                dest = Path(tmp) / dep["file"]
                sources.download_archive(dep, dest)
                self.assertEqual(dest.read_bytes(), b"verified")
                self.assertEqual(list(Path(tmp).iterdir()), [dest])
                calls = [call.args[0] for call in get.call_args_list]
                if first == b"verified":
                    self.assertEqual(calls, [primary])
                    self.assertEqual(log.getvalue(), "")
                else:
                    self.assertEqual(calls, [primary, mirror])
                    self.assertIn(primary, log.getvalue())
                    self.assertIn(mirror, log.getvalue())
                    self.assertIn("unavailable" if isinstance(first, URLError) else "10 bytes", log.getvalue())

    def test_invalid_mirror_never_replaces_a_verified_archive(self):
        dep = dict(name="example", version="1", url="https://primary.test/file",
                   mirrors=["https://backup.test/file"], sha256=hashlib.sha256(b"verified").hexdigest())
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(sources.upstream, "download", side_effect=lambda url, path: path.write_bytes(b"bad")):
            dest = Path(tmp) / "example.tar.gz"
            dest.write_bytes(b"verified")
            with self.assertRaisesRegex(ValueError, r"backup\.test/file.*example\.tar\.gz.*expected.*received"):
                sources.download_archive(dep, dest)
            self.assertEqual(dest.read_bytes(), b"verified")
            self.assertEqual(list(Path(tmp).iterdir()), [dest])

    def test_offline_mismatch_does_not_fetch_mirrors(self):
        dep = next(d for d in sources.lock() if d["name"] == "zlib")
        ffmpeg = "ffmpeg-9.1.tar.xz"
        with tempfile.TemporaryDirectory() as tmp, patch.object(sources, "selected", return_value=[dep]), \
                patch.object(sources.upstream, "verify_files", return_value={"file": ffmpeg}), \
                patch.object(sources.upstream, "download") as get:
            base = Path(tmp)
            for name in (ffmpeg, ffmpeg + ".asc", dep["file"]):
                (base / name).write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "zlib.*expected"):
                sources.prepare(dict(version="9.1", targets=["linux-x64"]), base / "out", offline=base)
            get.assert_not_called()

    def test_regular_nonempty_notices_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            tar = Path(tmp) / "lib.tar"
            with tarfile.open(tar, "w") as out:
                info = tarfile.TarInfo("lib/docs/COPYING")
                info.size = 3
                out.addfile(info, io.BytesIO(b"MIT"))
                out.addfile(tarfile.TarInfo("lib/empty"))
                link = tarfile.TarInfo("lib/link")
                link.type = tarfile.SYMTYPE
                link.linkname = "docs/COPYING"
                out.addfile(link)

            def notices(name):
                return sources.license_audit.scan(tar, "lib", {"notices": [name]}, {"include": "^src/"})[0]

            self.assertEqual(notices("docs/COPYING"), {"docs/COPYING": b"MIT"})
            for name in ("empty", "missing", "link"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "missing"):
                    notices(name)

    def test_corresponding_project_materials(self):
        with tempfile.TemporaryDirectory() as tmp:
            sources.snapshot(Path(tmp))
            for item in (".github/workflows/build.yml", "scripts/build.sh", "scripts/bootstrap.py", "config/dependencies.json",
                         "config/ffmpeg-release.asc", "config/profile.json", "tests/test_verify.py", "LICENSE",
                         "scripts/license_audit.py", "config/license-review.json", "config/notice-rules.json",
                         "config/UNICODE-LICENSE.txt", "config/FFMPEG-ATTRIBUTIONS.txt"):
                self.assertEqual((Path(tmp) / item).read_bytes(), (sources.ROOT / item).read_bytes())
            self.assertFalse((Path(tmp) / ".work").exists())

    def test_private_media_is_never_archived(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp).resolve() / "project"
            fake.mkdir()
            sources.snapshot(fake)
            paths = ("tests/private.jpg", "tests/test_recording.mp4", "scripts/IMG_001.HEIC",
                     "tests/media/test_secret.py", "docs/user.mov", "config/personal.json")
            for item in paths:
                (fake / item).parent.mkdir(parents=True, exist_ok=True)
                (fake / item).write_bytes(b"private")
            dest = Path(tmp) / "snapshot"
            with patch.object(sources, "ROOT", fake):
                sources.snapshot(dest)
            for item in paths:
                self.assertFalse((dest / item).exists())

    def test_amf_archive_only_contains_headers_and_license(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            names = {"LICENSE.txt", "amf/public/include/core/Version.h",
                     "amf/public/include/components/Component.h"}
            unwanted = {"bin/amfrt64.dll", "amf/public/include/core/test.dll", "samples/Other.h"}
            archive, packed = base / "sdk.tar.gz", base / "amf-headers.tar"
            with tarfile.open(archive, "w:gz") as sdk:
                for name in names | unwanted:
                    info = tarfile.TarInfo("sdk/" + name)
                    info.size = 3
                    sdk.addfile(info, io.BytesIO(b"MIT"))
            sources.amf_headers(archive, packed)
            with tarfile.open(packed) as headers:
                self.assertEqual(headers.getnames(), ["amf-headers/" + n for n in sorted(names)])
            first = packed.read_bytes()
            sources.amf_headers(archive, packed)
            self.assertEqual(first, packed.read_bytes())

            cache = base / "cache"
            dep = dict(file=packed.name, url="https://example.org/sdk.tar.gz",
                       upstream_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                       sha256=hashlib.sha256(first).hexdigest())
            with patch.object(sources.upstream, "download",
                              side_effect=lambda url, dest, limit: dest.write_bytes(archive.read_bytes())) as get:
                for name in ("fresh", "cached"):
                    out = base / name / packed.name
                    out.parent.mkdir()
                    sources.collect_amf(dep, out, cache)
                    self.assertEqual(out.read_bytes(), first)
                self.assertEqual(list(cache.iterdir()), [cache / packed.name])
                (cache / packed.name).write_bytes(b"broken")
                with self.assertRaisesRegex(ValueError, "expected"):
                    sources.collect_amf(dep, packed, cache)
                get.assert_called_once()

    def test_target_selection(self):
        linux = {"libdrm", "libva", "nv-codec-headers"}
        expected = {
            "windows-x64": {"libvpl", "nv-codec-headers", "amf-headers"},
            "linux-x64": linux | {"libvpl"},
            "linux-arm64": linux,
        }
        vendors = set.union(*expected.values())
        for target in sources.RUNNERS:
            packages = {d["name"] for d in sources.selected([target])}
            self.assertEqual(packages & vendors, expected.get(target, set()), target)
            self.assertNotIn("musl", packages)
            self.assertEqual("llvm" in packages, target.startswith("windows-"))
            self.assertIn("x265", packages)
        self.assertEqual(sources.selected(sources.RUNNERS), sources.lock())
        with self.assertRaises(ValueError):
            sources.selected(["windows"])

    @patch("scripts.record.subprocess.check_output", return_value="build tool 1")
    def test_per_target_build_metadata(self, _command):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CC="cc", CXX="c++"), \
                patch("scripts.record.platform.freedesktop_os_release", return_value={"PRETTY_NAME": "Ubuntu 22.04"}), \
                patch("scripts.record.os.confstr", create=True, return_value="glibc 2.35"):
            base = Path(tmp)
            (base / "release.json").write_text(json.dumps(dict(
                version="9.1", tag="v9.1-r1", commit="c" * 40)))
            (base / "dependencies.json").write_text(json.dumps(
                dict(ffmpeg={"sha256": "0" * 64}, dependencies=sources.lock())))
            for target in sources.RUNNERS:
                cuda = target == "windows-x64" or target.startswith("linux-")
                linux = target.startswith("linux-")
                compiler = "/usr/bin/clang-14" if linux else "/usr/bin/clang-18"
                flags = ["--nvcc=" + compiler] if cuda else []
                record.record(base, target, base, flags)
                info = sources.read(base / "build.json")
                self.assertEqual(info["x265_depths"], [8, 10])
                self.assertEqual("nasm" in info["tools"], target.endswith("-x64"))
                self.assertEqual(compiler in info["tools"], cuda)
                self.assertEqual(info["tools"].get("userland"), "Ubuntu 22.04" if linux else None)
                self.assertEqual(info["tools"].get("libc"), "glibc 2.35" if linux else None)
                self.assertEqual(info["dependencies"],
                                 {d["name"]: d["sha256"] for d in sources.selected([target])})
