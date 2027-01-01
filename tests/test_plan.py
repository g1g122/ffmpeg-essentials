"""Offline release discovery, revision ordering, and CI matrix regression checks."""

import json
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import package, plan, sources, verify


def release(tag, draft=False, prerelease=False):
    return dict(tag_name=tag, draft=draft, prerelease=prerelease)


class Planning(unittest.TestCase):
    def test_numerical_order_and_no_downgrade(self):
        old = [release(t) for t in ("v9.0.3-r5", "v9.0.12-r2", "v8.1.4-r9", "v9.0.12-r10",
                                   "v10.0-rc1", "master")]
        for version in ("8.1.5", "9.0.9", "9.0.12"):
            self.assertIsNone(plan.choose(version, old))
        self.assertEqual(plan.choose("9.0.12", old, force=True)["revision"], 11)
        self.assertEqual(plan.choose("9.0.13", old)["change"], "maintenance")
        self.assertEqual(plan.choose("9.1", old)["change"], "feature")
        self.assertEqual(plan.choose("10.0", old)["previous"], "v9.0.12-r10")
        self.assertEqual(plan.choose("8.1.4", old, force=True)["change"], "historical")
        self.assertEqual(plan.choose("9.1", [])["tag"], "v9.1-r1")

    def test_only_stable_releases_advance_numbering(self):
        entries = [release("v9.1-r1", draft=True), release("v10.0-r1", prerelease=True)]
        for force in (False, True, True):
            self.assertEqual(plan.choose("9.1", entries, force)["tag"], "v9.1-r1")
        self.assertEqual(plan.choose("9.0", entries)["previous"], "")
        entries.extend([release("v9.1-r1"), release("v9.1-r2", prerelease=True),
                        release("v9.1-r3", draft=True)])
        self.assertIsNone(plan.choose("9.1", entries))
        self.assertEqual(plan.choose("9.1", entries, force=True)["tag"], "v9.1-r2")
        self.assertEqual(plan.choose("9.1.1", entries)["tag"], "v9.1.1-r1")
        self.assertEqual(plan.choose("10.0", entries)["tag"], "v10.0-r1")
        entries.append(release("v10.0-r1"))
        self.assertEqual(plan.choose("9.1", entries, force=True)["tag"], "v9.1-r2")

    def test_only_public_stable_builds_supply_offline_comparison_history(self):
        archive = dict(name="manifest.json", state="uploaded")
        builds = [dict(release(tag), target_commitish="c" * 40, assets=[archive])
                  for tag in ("v9.0-r1", "v9.1-r1", "v9.1-r2", "v9.1-r3", "v9.1-r4", "master")]
        builds[2]["draft"] = True
        builds[3]["prerelease"] = True
        builds[4]["assets"] = []
        previous = dict(tag="v9.1-r1", run_id=512, commit="c" * 40, complete=True,
                        results={t: dict(status="passed") for t in plan.RUNNERS})
        self.assertEqual(plan.stable_builds(builds, previous), {
            "v9.0-r1": {"commit": "c" * 40}, "v9.1-r1": {"commit": "c" * 40, "run_id": 512}})
        previous["results"]["linux-x64"]["status"] = "failed"
        with self.assertRaisesRegex(ValueError, "incomplete or unverified"):
            plan.stable_builds(builds, previous)
        self.assertEqual(plan.stable_builds([], {}), {})

    @patch.object(plan, "api")
    def test_completed_candidates_suppress_repeat_builds(self, api):
        data = dict(artifacts=[dict(expired=False, workflow_run=dict(head_sha="a", id=36))])
        for state in ("success", "failure", "cancelled"):
            api.side_effect = [data, dict(path=".github/workflows/build.yml@main",
                                           event="schedule", conclusion=state)]
            self.assertEqual(plan.pending("a/b", "v9.1-r1", "a"), state == "success")
        api.side_effect = [data, data]
        self.assertFalse(plan.pending("a/b", "v9.1-r1", "b"))
        data["artifacts"][0]["expired"] = True
        self.assertFalse(plan.pending("a/b", "v9.1-r1", "a"))

    def test_comparison(self):
        dep = dict(name="dav1d", version="1.5.5", sha256="abc")
        old = dict(dependencies=dict(dependencies=[dep]), assets={"A": {"bytes": 234}},
                   results={"windows-x64": {"archive": "A"}})
        changes, sizes = plan.compare(old, [dict(dep, version="1.6.0", sha256="def")])
        self.assertEqual(changes, ["dav1d 1.5.5 → 1.6.0"])
        self.assertEqual(sizes["windows-x64"], 234)
        self.assertEqual(plan.compare(old, [dep])[0], [])
        dep.update(platform="windows-x64")
        self.assertEqual(plan.compare(old, [dict(dep, platform=["windows-x64", "linux"])])[0],
                         ["dav1d 适用平台 windows-x64 → linux、windows-x64"])

    def test_native_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "outputs"
            env = dict(GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(Path(tmp) / "summary"))
            with patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                plan.outputs("matrix", dict(targets=list(plan.RUNNERS), tag="v9.1-r1", version="9.1"))
            matrix = json.loads(dict(line.split("=", 1) for line in output.read_text().splitlines())["matrix"])
        self.assertEqual({job["target"] for job in matrix["include"]}, package.TARGETS)
        for job in matrix["include"]:
            if job["target"].startswith("windows-"):
                self.assertIn("windows-", job["runner"])
                self.assertIn("ubuntu-", job["compiler"])
            else:
                self.assertEqual(job["runner"], job["compiler"])

    def test_configuration_is_reviewed(self):
        profile = sources.read(plan.ROOT / "config/profile.json")
        self.assertEqual(profile["license"], "GPL-3.0-or-later")
        self.assertTrue(set(verify.BUILD_FLAGS.split()) <= set(profile["flags"]))
        self.assertEqual(set(profile["platforms"]), {"windows", "linux", "macos"})
        self.assertEqual(set(profile["targets"]), {"windows-x64", "linux-x64"})
        vendors = {"--enable-libvpl", "--enable-ffnvcodec", "--enable-cuda-llvm", "--enable-nvenc",
                   "--enable-nvdec", "--enable-cuvid", "--enable-amf"}
        forbidden = {"--enable-nonfree", "--enable-cuda-nvcc", "--enable-cuda-sdk",
                     "--enable-libnpp", "--enable-libfdk-aac"}
        for target in plan.RUNNERS:
            opts = (profile["flags"] + profile["platforms"][target.partition("-")[0]]
                    + profile["targets"].get(target, []))
            self.assertFalse(forbidden.intersection(opts))
            expected = {"windows-x64": vendors, "linux-x64": vendors - {"--enable-amf"},
                        "linux-arm64": vendors - {"--enable-amf", "--enable-libvpl"}}
            self.assertEqual(vendors.intersection(opts), expected.get(target, set()))
            linux = {"--enable-libdrm", "--enable-vaapi", "--enable-v4l2-m2m"}
            self.assertEqual(linux.intersection(opts), linux if target.startswith("linux-") else set())
        deps = {entry["name"] for entry in sources.lock()}
        self.assertEqual(deps, set(("ogg vorbis opus lame zlib webp vpx x264 x265 aom dav1d zimg "
                                    "freetype fribidi harfbuzz ass libva libdrm mingw-w64 llvm "
                                    "libvpl nv-codec-headers amf-headers").split()))
