"""Runner tool selection and binary-only fallback tests. No installations or network."""

import contextlib
import io
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import bootstrap, plan


class ToolPreparation(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tools = Path(temp.name)
        self.commands = self.mock("subprocess.run")
        self.which = self.mock("shutil.which", return_value="/usr/bin/tool")

    def mock(self, name, **kwargs):
        replacement = patch("scripts.bootstrap." + name, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def simulate(self, target, installed):
        seen = set()

        def inspect(name):
            # A second probe represents the tool after its installation.
            if name in seen:
                return bootstrap.requirements(target)[name]
            seen.add(name)
            return installed.get(name, ())

        self.mock("version", side_effect=inspect)
        bootstrap.prepare(target, self.tools)
        return [call.args[0] for call in self.commands.call_args_list]

    def test_satisfied_runner_never_installs_or_updates(self):
        for target in plan.RUNNERS:
            with self.subTest(target=target):
                requirements = bootstrap.requirements(target)
                self.assertEqual("nasm" in requirements, target.endswith("-x64"))
                self.assertEqual("clang-18" in requirements, target == "windows-x64")
                self.assertEqual(self.simulate(target, requirements), [])
        self.assertFalse((self.tools / "requirements.txt").exists())

    def test_first_intel_mac_does_not_upgrade_cmake_or_pull_homebrew_python(self):
        calls = self.simulate("macos-x64", {
            "cmake": (4, 4, 3), "ninja": (1, 13, 2), "pkg-config": (3, 0, 6),
            "autoconf": (2, 73), "glibtoolize": (2, 6, 2)})
        self.assertEqual(calls[0], ["brew", "install", "--force-bottle", "automake", "nasm"])
        self.assertEqual(self.commands.call_args_list[0].kwargs["env"]["HOMEBREW_NO_AUTO_UPDATE"], "1")
        self.assertIn("--only-binary=:all:", calls[-1])
        self.assertIn("--require-hashes", calls[-1])
        self.assertIn("--no-deps", calls[-1])
        pins = (self.tools / "requirements.txt").read_text()
        self.assertTrue(pins.startswith("meson=="))
        self.assertEqual(len(pins.splitlines()), 1)

    def test_arm_mac_avoids_nasm_and_only_replaces_outdated_tools(self):
        installed = bootstrap.requirements("macos-arm64")
        installed.update(cmake=(3, 16, 9), ninja=(1, 13, 2))
        del installed["glibtoolize"]
        calls = self.simulate("macos-arm64", installed)
        self.assertEqual(calls[0], ["brew", "install", "--force-bottle", "libtool"])
        self.assertTrue((self.tools / "requirements.txt").read_text().startswith("cmake=="))

    def test_windows_cross_host_installs_only_missing_packages(self):
        installed = bootstrap.requirements("windows-x64")
        del installed["nasm"]
        calls = self.simulate("windows-x64", installed)
        self.assertEqual(calls, [["sudo", "apt-get", "update"],
                                 ["sudo", "apt-get", "install", "-y", "--no-install-recommends", "nasm"]])

    def test_linux_pinned_wheels_use_no_system_package_manager(self):
        installed = bootstrap.requirements("linux-arm64")
        del installed["cmake"], installed["meson"]
        calls = self.simulate("linux-arm64", installed)
        self.assertEqual(len(calls), 2)
        pins = (self.tools / "requirements.txt").read_text().splitlines()
        self.assertEqual([line.split("==")[0] for line in pins], ["cmake", "meson"])
        for _, digests in bootstrap.WHEELS.values():
            self.assertTrue(digests)
            for sha in digests:
                self.assertRegex(sha, "^[0-9a-f]{64}$")

    def test_broken_installation_stops_before_build(self):
        self.mock("version", side_effect=lambda name: () if name == "meson" else (99, 0))
        with self.assertRaisesRegex(RuntimeError, "macos-x64: meson"):
            bootstrap.prepare("macos-x64", self.tools)

    def test_version_detection(self):
        query = self.mock("subprocess.check_output", side_effect=[
            "cmake version 4.4.3\n", "NASM version 2.16.01\n", "automake (GNU automake) 1.20\n",
            "3.0.6\n", FileNotFoundError(), CalledProcessError(1, "tool"), "not a version"])
        self.assertEqual(bootstrap.version("cmake"), (4, 4, 3))
        self.assertEqual(bootstrap.version("nasm"), (2, 16, 1))
        self.assertEqual(query.call_args.args[0], ["nasm", "-v"])
        self.assertEqual(bootstrap.version("automake"), (1, 20))
        self.assertEqual(bootstrap.version("pkg-config"), (3, 0, 6))
        for _ in range(3):
            self.assertFalse(bootstrap.version("tool"))
