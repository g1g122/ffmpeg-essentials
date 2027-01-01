"""Shared source availability, including delayed re-runs of individual jobs."""

import contextlib
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import artifacts


class ArtifactsTest(unittest.TestCase):
    def setUp(self):
        self.plan = dict(tag="v9.1-r1", repository="example/essentials", commit="a" * 40,
                         run_id=91, source_attempt=2, targets=["windows-x64"])
        self.now = datetime.now(timezone.utc)
        self.items = [dict(name=name, workflow_run=dict(id=91, head_sha="a" * 40),
                           expired=False, expires_at=self.expires(10))
                      for name in ("source-2", "runtimes-2")]

    def expires(self, days, hours=0):
        return (self.now + timedelta(days=days, hours=hours)).isoformat().replace("+00:00", "Z")

    def test_earlier_actual_expiry_bounds_both_binary_lifetimes(self):
        for limit in (3, 7):
            self.assertEqual(artifacts.retention(self.plan, self.items, limit, self.now), limit)
        for index in (0, 1):
            items = self.items.copy()
            items[index] = dict(items[index], expires_at=self.expires(3, 5))
            for limit in (3, 7):
                self.assertEqual(artifacts.retention(self.plan, items, limit, self.now), 2)
            items[index]["expires_at"] = self.expires(1, 5)
            with self.assertRaisesRegex(ValueError, "expire too soon"):
                artifacts.retention(self.plan, items, 7, self.now)

    def test_both_artifacts_must_match_prepare(self):
        for changes in (dict(name="source-1"), dict(expired=True), dict(workflow_run=None),
                        dict(workflow_run=dict(id=92, head_sha="a" * 40)),
                        dict(workflow_run=dict(id=91, head_sha="b" * 40))):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "mismatched"):
                artifacts.retention(self.plan, [dict(self.items[0], **changes), self.items[1]], 3, self.now)
        with self.assertRaises(ValueError):
            artifacts.retention(self.plan, self.items[:1], 3, self.now)
        for key in ("source_attempt", "run_id"):
            with self.assertRaises(ValueError):
                artifacts.instructions({**self.plan, key: 0})

    def test_job_retry_uses_original_source_ids_and_attempt(self):
        with TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            Path("source").mkdir()
            Path("source/release.json").write_text(json.dumps(self.plan))
            env = dict(GITHUB_REPOSITORY=self.plan["repository"], GITHUB_RUN_ID="91", GITHUB_RUN_ATTEMPT="4",
                       GITHUB_SHA=self.plan["commit"], TARGET="windows-x64", SOURCE_ID="11", RUNTIMES_ID="12",
                       GITHUB_OUTPUT="output")
            with patch.dict(os.environ, env), patch.object(artifacts, "metadata") as get:
                for stage in ("native", "tested"):
                    get.side_effect = self.items
                    with patch.object(sys, "argv", ["artifacts.py", stage]):
                        artifacts.main()
                self.assertEqual([item.args[1] for item in get.call_args_list], ["11", "12"] * 2)
            self.assertEqual(Path("output").read_text().splitlines(), ["days=3", "days=7"])
            notice = Path("SOURCE.txt").read_text()
            for value in ("source-2", "runtimes-2", "source.tar", "runtimes.tar", self.plan["commit"],
                          "source/release.json", "source/dependencies.json", "GPL-3.0-or-later"):
                self.assertIn(value, notice)
            self.assertNotIn("releases/download", notice)
