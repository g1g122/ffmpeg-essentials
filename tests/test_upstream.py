"""Offline release discovery and source authentication regression tests."""

import hashlib
from io import BytesIO
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import upstream


def release_links(version):
    name = f"ffmpeg-{version}.tar.xz"
    return (f'<a href="https://ffmpeg.org/releases/{name}">xz</a>'
            f"<a href='releases/{name}.asc'>signature</a>")


class DiscoveryTest(unittest.TestCase):
    def test_newest_branch_and_numeric_patch_win_over_page_order(self):
        html = "".join(release_links(v) for v in
                       ["9.0.12", "9.1", "9.1.10", "9.1.2", "8.1.30", "10.0-rc1", "snapshot"])
        html += release_links("20.0").replace("ffmpeg.org", "example.org")
        self.assertEqual(upstream.latest_from_page(html), "9.1.10")
        self.assertLess(upstream.version_key("9.9.9"), upstream.version_key("9.10"))
        self.assertEqual(upstream.version_key("9.1"), (9, 1, 0))

    def test_reject_missing_page_or_missing_newest_signature(self):
        for page in ("", release_links("9.0") + '<a href="/releases/ffmpeg-9.1.tar.xz">xz</a>'):
            with self.subTest(page=page), self.assertRaises(ValueError):
                upstream.latest_from_page(page)

    def test_reject_non_release_input_before_network(self):
        with patch.object(upstream, "download") as download:
            for v in ("master", "8", "n9.1", "9.1-rc1", "9.1.2.3", "９.1", "9.01", "../9.1", "9.1\n"):
                with self.subTest(version=v), self.assertRaises(ValueError):
                    upstream.verify_download(v, Path("."))
            download.assert_not_called()


class VerificationTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.archive = self.path / "ffmpeg-9.1.tar.xz"
        self.signature = self.path / (self.archive.name + ".asc")

    def create_archive(self, version, release):
        self.signature.write_bytes(b"test")
        with tarfile.open(self.archive, "w:xz") as tar:
            info = tarfile.TarInfo(f"ffmpeg-{version}/RELEASE")
            info.size = len(release)
            tar.addfile(info, BytesIO(release))

    @patch.object(upstream, "_verify_signature")
    def test_manifest_hashes_original_signed_bytes(self, verify):
        self.create_archive("9.1", b"9.1\n")
        manifest = upstream.verify_files("9.1", self.path)
        verify.assert_called_once_with(self.archive, self.signature)
        self.assertEqual(manifest["sha256"], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        self.assertEqual(manifest["signature_sha256"], hashlib.sha256(b"test").hexdigest())

    @patch.object(upstream, "_verify_signature")
    def test_reject_valid_but_relabelled_sources(self, _verify):
        for folder in ("9.0", "9.1"):
            self.create_archive(folder, b"9.0\n")
            with self.subTest(folder=folder), self.assertRaisesRegex(ValueError, "RELEASE"):
                upstream.verify_files("9.1", self.path)

    @patch.object(upstream.subprocess, "run")
    def test_check_fingerprint_even_with_gpg_success(self, run):
        good = b"[GNUPG:] GOODSIG B4322F04D67658D8 FFmpeg\n"
        valid = f"[GNUPG:] VALIDSIG {upstream.SIGNER} 2026-01-01 ...\n".encode()
        for status in (b"", good + b"[GNUPG:] VALIDSIG 12345678 2026-01-01 ...",
                       good.replace(b"GOODSIG", b"REVKEYSIG") + valid,
                       good.replace(b"GOODSIG", b"EXPKEYSIG") + valid):
            run.return_value.stdout = status
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, "signature"):
                upstream._verify_signature(self.archive, self.signature)
        run.return_value.stdout = good + valid
        upstream._verify_signature(self.archive, self.signature)

    @patch.object(upstream, "_verify_signature", side_effect=subprocess.CalledProcessError(1, "gpg"))
    @patch.object(upstream, "download", side_effect=lambda url, path, *args: path.write_bytes(b"bad"))
    def test_failed_download_does_not_replace_existing_archive(self, _download, _verify):
        self.archive.write_bytes(b"original")
        with self.assertRaises(subprocess.CalledProcessError):
            upstream.verify_download("9.1", self.path)
        self.assertEqual(self.archive.read_bytes(), b"original")
        self.assertFalse(self.signature.exists())
