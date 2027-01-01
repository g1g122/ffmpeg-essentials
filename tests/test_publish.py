"""Exercise the manual publication gate without contacting any repository."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import publish


class PublishTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "candidate"
        self.repo, self.sha, self.tag = "example/test", "a" * 40, "v9.1-r1"
        self.enterContext(patch.dict(os.environ, {
            "GITHUB_REPOSITORY": self.repo, "GITHUB_SHA": self.sha, "GITHUB_REF_TYPE": "branch",
            "GITHUB_REF_NAME": "main", "GH_TOKEN": "dummy", "GITHUB_EVENT_NAME": "workflow_dispatch",
        }))
        self.build = {
            "id": 123, "head_sha": self.sha, "head_branch": "main", "status": "completed",
            "event": "schedule", "conclusion": "success", "path": ".github/workflows/build.yml@main",
            "head_repository": {"full_name": self.repo}, "repository": {"full_name": self.repo},
        }
        self.project = {"full_name": self.repo, "default_branch": "main", "visibility": "public"}
        self.manifest = dict(run_id=123, tag=self.tag, commit=self.sha, repository=self.repo,
                             results={"windows-x64": {"device_tests": {"nvenc.encode": "skipped"}}})
        self.validate = self.enterContext(patch.object(publish.package, "validate", return_value=self.manifest))
        self.enterContext(patch.object(subprocess, "check_output", side_effect=self.api))
        self.enterContext(patch.object(subprocess, "run", side_effect=self.command))
        self.enterContext(patch.object(publish, "print", create=True))
        self.assets, self.releases, self.tags, self.writes = [], [], [], []
        self.fault = None

    def api(self, cmd, **kwargs):
        self.assertEqual(cmd[:2], ["gh", "api"])
        base = f"repos/{self.repo}"
        key = cmd[2].removeprefix(base)
        if "--method" in cmd:
            method = cmd[cmd.index("--method") + 1]
            payload = json.loads(kwargs["input"])
            self.writes.append((method, key, payload))
            if method == "POST":
                self.assertTrue(payload["draft"])
                self.draft = dict(id=17, **payload)
                self.releases.append(self.draft)
                return json.dumps(self.draft)
            self.assertEqual((method, key), ("PATCH", "/releases/17"))
            return json.dumps(dict(draft=False, html_url="release", tag_name=self.tag))
        if key == "":
            return json.dumps(self.project)
        if key == "/actions/runs/123":
            return json.dumps(self.build)
        if key == "/releases/17":
            return json.dumps(self.draft)
        self.assertEqual(cmd[3:], ["--paginate", "--slurp"])
        result = {"/tags?per_page=100": self.tags, "/releases?per_page=100": self.releases,
                  "/releases/17/assets?per_page=100": self.assets}[key]
        return json.dumps([[], result])  # second page must also be inspected

    def command(self, cmd, check):
        self.assertTrue(check)
        if cmd[1] == "run":
            self.assertEqual(cmd[2:], ["download", "123", "--repo", self.repo, "--name",
                                       f"candidate-{self.tag}", "--dir", str(self.directory)])
            (self.directory / "RELEASE.md").write_bytes(b"notes\n")
            (self.directory / "SHA256SUMS").write_bytes(b"checksums")
            return
        path = Path(cmd[cmd.index("--input") + 1])
        self.assertEqual(cmd[2], f"https://uploads.github.com/repos/{self.repo}/releases/17/assets?name={path.name}")
        if self.fault == "upload":
            raise subprocess.CalledProcessError(1, cmd)
        asset = dict(name=path.name, size=path.stat().st_size, state="uploaded",
                     digest="sha256:" + publish.package.digest(path))
        if self.fault:
            asset[self.fault] = "wrong"
        self.assets.append(asset)

    def promote(self, confirmation=""):
        publish.publish(123, self.tag, self.directory, confirmation)

    def test_device_failure_requires_approval_bound_to_this_candidate_before_drafting(self):
        self.manifest["results"]["windows-x64"]["device_tests"]["nvenc.encode"] = "failed"
        self.manifest["results"]["linux-arm64"] = {"device_tests": {"v4l2m2m.decode": "failed"}}
        code = publish.package.hardware_confirmation(self.manifest)
        self.assertRegex(code, "^HW-[A-F0-9]{16}$")
        for index, other in enumerate(("", "true", self.tag,
                                       publish.package.hardware_confirmation(dict(self.manifest, run_id=124)),
                                       publish.package.hardware_confirmation(dict(self.manifest, assets={"changed": 1})))):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "separate confirmation") as error:
                self.promote(other)
            self.assertIn("windows-x64/nvenc.encode", str(error.exception))
            self.assertIn("linux-arm64/v4l2m2m.decode", str(error.exception))
            self.assertFalse(self.writes or self.assets)
            self.directory = self.directory.parent / f"retry-{index}"
        self.promote(code)
        self.assertEqual([op for op, _, _ in self.writes], ["POST", "PATCH"])

    def test_confirmation_never_bypasses_core_audit(self):
        self.manifest["results"]["windows-x64"]["device_tests"]["nvenc.encode"] = "failed"
        self.validate.side_effect = ValueError("missing required interface")
        with self.assertRaisesRegex(ValueError, "missing required interface"):
            self.promote(publish.package.hardware_confirmation(self.manifest))
        self.assertFalse(self.writes or self.assets)

    def test_manual_promotion_after_complete_upload(self):
        self.promote()
        self.validate.assert_called_once_with(self.directory)
        self.assertEqual([op for op, _, _ in self.writes], ["POST", "PATCH"])
        self.assertEqual(self.writes[0][2]["target_commitish"], self.sha)
        self.assertEqual({a["name"] for a in self.assets}, {"RELEASE.md", "SHA256SUMS"})
        self.assertEqual(self.writes[1][2], {"draft": False, "make_latest": "true", "prerelease": False})

    def test_order_latest_by_numeric_version_and_revision(self):
        for other, expected in [("v9.0.99-r8", "true"),
                                ("v10.0-r1", "false"), ("v9.1.1-r1", "false")]:
            self.releases = [dict(tag_name=other, draft=False, prerelease=False)]
            with self.subTest(tag=other):
                self.assertEqual(publish.check_history(self.repo, self.tag), expected)

    def test_publication_rechecks_the_sequence_before_and_after_upload(self):
        with self.assertRaisesRegex(ValueError, "Expected next stable release v9.1-r1"):
            publish.check_history(self.repo, "v9.1-r2")
        self.releases = [dict(tag_name="v9.1-r1", draft=False, prerelease=False),
                         dict(tag_name="v9.1-r3", draft=False, prerelease=True)]
        self.assertEqual(publish.check_history(self.repo, "v9.1-r2"), "true")
        self.releases.append(dict(tag_name="v9.1-r2", id=17, draft=True))
        self.assertEqual(publish.check_history(self.repo, "v9.1-r2", 17), "true")
        self.releases.append(dict(tag_name="v9.1-r10", draft=False, prerelease=False))
        with self.assertRaisesRegex(ValueError, "Expected next stable release v9.1-r11"):
            publish.check_history(self.repo, "v9.1-r2", 17)

    def test_manual_default_branch_and_success_required(self):
        for record, field, value in [
            (os.environ, "GITHUB_EVENT_NAME", "schedule"), (os.environ, "GITHUB_REF_TYPE", "tag"),
            (self.project, "visibility", "private"), (self.project, "default_branch", "other"),
            (self.build, "path", ".github/workflows/test.yml"), (self.build, "event", "pull_request"),
            (self.build, "head_branch", "other"), (self.build, "head_sha", "b" * 40),
            (self.build, "conclusion", "failure"), (self.build, "status", "in_progress"),
            (self.build, "head_repository", {"full_name": "fork/test"}),
        ]:
            with self.subTest(field=field), patch.dict(record, {field: value}), self.assertRaises(ValueError):
                self.promote()
        self.assertFalse(self.writes)
        self.validate.assert_not_called()

    def test_candidate_must_pass_audit_and_match_approval(self):
        for key in ("run_id", "tag", "commit", "repository"):
            with self.subTest(key=key), patch.dict(self.manifest, {key: "different"}), self.assertRaises(ValueError):
                self.promote()
            self.directory = self.directory.parent / key
        self.validate.side_effect = ValueError("partial")
        with self.assertRaisesRegex(ValueError, "partial"):
            self.promote()
        self.assertFalse(self.writes)

    def test_reject_collisions_including_unpublished_drafts(self):
        self.releases.append(dict(tag_name=self.tag, id=18, draft=True))
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.promote()
        self.directory = self.directory.parent / "retry"
        self.releases.clear()
        self.tags.append({"name": self.tag})
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.promote()
        self.assertFalse(self.writes)

    def test_upload_or_remote_audit_failure_leaves_draft(self):
        for fault in ["upload", "digest", "state", "name", "size"]:
            self.fault = fault
            self.directory = self.directory.parent / fault
            self.writes.clear()
            self.releases.clear()
            self.assets.clear()
            with self.subTest(fault=fault), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                self.promote()
            self.assertEqual([op for op, _, _ in self.writes], ["POST"])
            self.assertTrue(self.draft["draft"])
