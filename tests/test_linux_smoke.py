"""Validate the driverless test's protocol without requiring Docker on all platforms."""

from pathlib import Path
from subprocess import CompletedProcess
import unittest
from unittest.mock import patch

from scripts import linux_smoke as smoke


IMAGE_ID = "sha256:" + "e" * 64
HEADER = b"ubuntu 22.04 x86_64 glibc 2.35\n"
STREAMS = b'{"streams":[{"codec_name":"h264","width":96,"height":64},{"codec_name":"aac"}]}\0'
PICTURES = b"30720\n" + bytes(range(256)) * 120
AUDIO = bytes(range(256)) * 375
OUTPUT = HEADER + STREAMS + PICTURES + AUDIO


class LinuxCompatibility(unittest.TestCase):
    def test_fresh_driverless_container_per_userland(self):
        for key, image, arch, header in (
            ("linux.jammy", "ubuntu:22.04", "x64", HEADER),
            ("linux.bookworm", "debian:12-slim", "arm64", b"debian 12 aarch64 glibc 2.36\n"),
        ):
            with self.subTest(key=key), patch("subprocess.check_output", return_value=IMAGE_ID), \
                    patch("subprocess.run", return_value=CompletedProcess([], 0, OUTPUT.replace(HEADER, header))) as run:
                metrics = smoke.run(key, Path("bin"), arch)
                self.assertEqual(metrics["image"], image)
                self.assertEqual(metrics["image_id"], IMAGE_ID)
                self.assertEqual((metrics["frames"], metrics["samples"]), (5, 48000))
                args = run.call_args.args[0]
                self.assertIn(image, args)
                self.assertIn("--network=none", args)
                self.assertIn("--read-only", args)
                self.assertIn("--env=NVIDIA_VISIBLE_DEVICES=void", args)
                self.assertIn(f"{Path('bin').resolve()}:/opt/bin:ro", args)
                self.assertNotIn("--device", args)
                self.assertNotIn("--gpus", args)
                self.assertIn("-hwaccel none", args[-1])

    def test_unusable_media_or_wrong_userland_fails_even_with_exit_zero(self):
        for bad in (
            OUTPUT.replace(b"2.35", b"2.39"), OUTPUT.replace(b"x86_64", b"aarch64"),
            OUTPUT.replace(b"h264", b"hevc"), OUTPUT.replace(b"96", b"48"),
            OUTPUT.replace(b"30720", b"30719"), OUTPUT[:-1000],
            HEADER + STREAMS + PICTURES + bytes(len(AUDIO)),
            HEADER + STREAMS + PICTURES[:-smoke.FRAME] + bytes(smoke.FRAME) + AUDIO,
        ):
            with self.assertRaises(ValueError):
                smoke.measure("linux.jammy", "x64", IMAGE_ID, bad)

    @patch("subprocess.run", return_value=CompletedProcess([], 127, b"", b"missing libc.so.6"))
    def test_subprocess_error_identifies_distribution(self, run):
        with self.assertRaisesRegex(RuntimeError, "debian:12-slim.*missing libc"):
            smoke.run("linux.bookworm", Path("bin"), "arm64")
