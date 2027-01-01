"""Private runner checks. No FFmpeg, network, device or personal media required."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

from scripts import local, view

if __package__:
    from .test_verify import features
else:
    from test_verify import features


def frame(idx=0, pts=0, duration=1):
    return f"{idx}, {pts}, {pts}, {duration}, 100, " + "0" * 64 + "\n"


def video(name, digest="a", **actual):
    return dict(scope="media", name=name, sha256=digest, actual=actual, status="passed")


class LocalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "media"
        self.bin = self.root / "bin"
        self.out = self.root / "results"
        self.media.mkdir()
        self.bin.mkdir()
        # The CLI is intentionally disabled on Actions. Exercise the offline code only.
        env = patch.dict(os.environ, {"GITHUB_ACTIONS": "false"})
        env.start()
        self.addCleanup(env.stop)

    def test_scan_recurses_by_suffix_and_signature_and_skips_dot_files(self):
        for name in ("a.MOV", ".hidden.jpg", ".cache/1.wav", "nested/IMG.HEIC", "notes.txt"):
            dest = self.media / name
            dest.parent.mkdir(exist_ok=True)
            dest.touch()
        (self.media / "no-extension").write_bytes(b"\0\0\0\x1cftypisom")
        self.assertEqual([file.name for file in local.scan(self.media)], ["a.MOV", "no-extension", "IMG.HEIC"])

    def test_linked_inputs_never_followed(self):
        (self.media / "secret.jpg").touch()
        try:
            (self.media / "linked").symlink_to(self.media, target_is_directory=True)
            (self.media / "alias.jpg").symlink_to(self.media / "secret.jpg")
        except OSError:
            self.skipTest("OS does not permit creating symbolic links")
        self.assertEqual([p.name for p in local.scan(self.media)], ["secret.jpg"])

    def test_paths_are_private_disjoint_and_fresh(self):
        for out in (self.media, self.media / "tmp", self.bin / "out", self.root, local.ROOT / "leak"):
            with self.subTest(out=out), self.assertRaises(ValueError):
                local.check_paths(self.media, out, self.bin)
        self.assertEqual(local.check_paths(self.media, self.out, self.bin)[1], self.out)
        with patch.dict(os.environ, GITHUB_ACTIONS="true"), self.assertRaisesRegex(ValueError, "GitHub Actions"):
            local.check_paths(self.media, self.out, self.bin)

    @patch("scripts.local.subprocess.run")
    def test_no_stdin_or_accidental_overwrite_and_no_report_inherited(self, run):
        with patch.dict(os.environ, FFREPORT="file=private.log"):
            runner = local.Runner(self.bin, 12)
        run.return_value = subprocess.CompletedProcess([], 0, b"ok")
        runner.run("ffmpeg", *local.INPUT, "-i", "source.jpg")
        args = run.call_args.args[0]
        self.assertTrue({"-n", "-nostdin", "-xerror"} <= set(args))
        self.assertNotIn("-y", args)
        self.assertEqual(args[args.index("-protocol_whitelist") + 1], "file")
        self.assertFalse({"concat", "hls", "dash"} & set(local.FORMATS.split(",")))
        self.assertNotIn("FFREPORT", run.call_args.kwargs["env"])

    def test_compare_nested_fields_including_arrays_and_types(self):
        actual = {"tags": {"title": "a", "location": "a"}, "decoded": [[1, 2]], "audio": True}
        local.compare_fields({"tags": {"title": "a"}, "decoded": [[1, 2]]}, actual)
        for bad in ({"tags": {"title": "b"}}, {"frames": 1}, {"decoded": [[2, 1]]}, {"audio": 1}):
            with self.assertRaises(ValueError):
                local.compare_fields(bad, actual)

    def test_revision_bound_to_both_programs(self):
        common = dict(target="linux-arm64", version="9.1")
        hashes = dict(ffmpeg="a" * 64, ffprobe="b" * 64)
        self.assertEqual(local.identify(self.bin, hashes, "9.1", "linux-arm64"), "9.1")
        (self.root / "build.json").write_text(json.dumps(dict(common, tag="v9.1-r4")))
        (self.root / "features.json").write_text(json.dumps(dict(
            common, binaries={name: dict(sha256=sha) for name, sha in hashes.items()})))
        self.assertEqual(local.identify(self.bin, hashes, "9.1", "linux-arm64"), "v9.1-r4")
        hashes["ffprobe"] = "c" * 64
        with self.assertRaisesRegex(ValueError, "do not match"):
            local.identify(self.bin, hashes, "9.1", "linux-arm64")

    def test_decoded_evidence_ignores_muxer_version_counts_audio_and_timing(self):
        path = self.root / "sha"
        body = ("#media_type 0: video\n#dimensions 0: 16x8\n#media_type 1: audio\n" +
                frame() + frame(0, 1) + frame(0, 3) + frame(1, 0, 1024))
        path.write_text("#software: Lavf1\n" + body)
        tracks, digest = local.read_hashes(path)
        self.assertEqual(tracks[0], dict(kind="video", count=3, width=16, height=8, pts_deltas=[[1, 1], [2, 1]]))
        self.assertEqual(tracks[1], dict(kind="audio", count=1024))
        path.write_text("#software: Lavf2\n" + body)
        self.assertEqual(local.read_hashes(path)[1], digest)
        path.write_text(body + frame(1, 1024, 1024))
        self.assertNotEqual(local.read_hashes(path)[1], digest)
        for bad in (body.replace("100,", "0,"), "#media_type 0: video\n", "", body + "#media_type 2: audio\n"):
            path.write_text(bad)
            with self.assertRaises(ValueError):
                local.read_hashes(path)

    def test_grid_uses_filter_clock_and_checks_composite_resolution(self):
        grid = dict(width=4032, height=3024, nb_tiles=48)
        info = dict(format=dict(format_name="mov"),
                    streams=[dict(index=0, codec_name="hevc", codec_type="video",
                                  disposition={}, width=512, height=512)],
                    stream_groups=[dict(type="Tile Grid", index=2, components=[grid])])
        runner = local.Runner(self.bin, 3)
        preview = self.root / "preview.png"

        def run(tool, *args):
            if tool == "ffprobe":
                return json.dumps(info if "-show_streams" in args else {}).encode()
            self.assertIn("[0:g:2]", args[args.index("-filter_complex") + 1])
            if "-f" in args:
                self.assertIn("filter", args)
                Path(args[-1]).write_text("#media_type 0: video\n#dimensions 0: 4032x3024\n" + frame())
            else:
                preview.write_bytes(b"png")

        runner.run = run
        data = runner.inspect(self.media / "one.heic", preview)
        self.assertEqual((data["width"], data["height"], data["tiles"]), (4032, 3024, 48))
        grid["width"] = 4096
        with self.assertRaisesRegex(ValueError, "incomplete HEIF grid"):
            runner.inspect(self.media / "one.heic", preview)

    def test_expected_rejection_must_not_mask_a_failure(self):
        path = self.media / "damaged.mp4"
        path.write_bytes(b"unchanged")
        runner = Mock()
        for error, state in ((local.Rejected("invalid data"), "passed"), (ValueError("bad path"), "failed"),
                             (subprocess.TimeoutExpired("ffprobe", 30), "failed")):
            runner.inspect.side_effect = error
            result = local.check_file(runner, path, path.name, 1, self.out, {"reject": True})
            self.assertEqual(result["status"], state)
            self.assertFalse(list(self.root.glob(".media-check-*")))
            self.assertEqual(path.read_bytes(), b"unchanged")

    def test_clip_hash_is_of_decoded_media(self):
        runner = local.Runner(self.bin, 5, clips=True)
        runner.work = self.out
        self.out.mkdir()
        checks = self.out / "clip.sha256"
        media = dict(audio_tracks=1)
        args = (self.media / "a.flac", self.out / "a.m4a", media, None)

        def simulated(tool, *args):
            if args[-1] == checks:
                self.assertEqual(args[-2], "framehash")
                checks.write_text("#media_type 0: audio\n" + frame(duration=1024))
        with patch.object(runner, "run", side_effect=simulated):
            checksum = runner.clip(*args)
        self.assertEqual(checksum, local.read_hashes(checks)[1])
        self.assertEqual(len(checksum), 64)

    def test_tagged_hdr_and_dolby_constraints(self):
        for transfer, profile, compatible, expected in [
            ("smpte2084", 8, 1, True), ("arib-std-b67", 8, 4, True), ("smpte2084", 8, 4, False),
            ("smpte2084", 5, 0, False), ("smpte2084", 7, 6, False),
        ]:
            record = local.describe_video(dict(codec_name="hevc", width=1920, height=1080,
                                               color_transfer=transfer, color_primaries="bt2020",
                                               color_space="bt2020nc"),
                                          [dict(dv_profile=profile, dv_bl_signal_compatibility_id=compatible)])
            self.assertEqual(local.tone_map(record), expected)
            del record["dolby"]
            self.assertTrue(local.tone_map(record))
            del record["color_space"]
            self.assertFalse(local.tone_map(record))

    def test_baseline_distinguishes_regression_change_and_missing(self):
        old = video("a.jpg", decode_seconds=1, frames=2)
        for now, state in [(video("renamed.jpg", decode_seconds=1, frames=2), "passed"),
                           (video("a.jpg", digest="b"), "uncovered"),
                           (video("a.jpg", decode_seconds=1.4, frames=2), "manual"),
                           (video("a.jpg", decode_seconds=1, frames=1), "manual"),
                           (dict(old, status="failed"), "failed")]:
            result, = local.differences([now], {"checks": [old]}, 1.25)
            self.assertEqual(result["status"], state)
        device = dict(scope="hardware", id="hw.cuda.scale", status="passed")
        for state in ("skipped", "failed", "passed"):
            result, = local.differences([dict(device, status=state)], {"checks": [device]}, 1.25)
            self.assertEqual(result["status"], state)

    def test_device_comparisons_do_not_mix_qsv_modes_or_adapters(self):
        basic = dict(scope="hardware", id="hw.qsv.encode", status="passed", category="passed")
        pool = dict(basic, id="hw.qsv.encode_pool64")
        current = [basic, dict(pool, category="parameters", status="failed")]
        result, = local.differences(current, {"checks": [pool]}, 1.25)
        self.assertEqual((result["status"], result["name"]), ("failed", "hw.qsv.encode_pool64"))
        default, = local.differences(current, {"checks": [current[0]]}, 1.25)
        self.assertEqual(default["status"], "passed")
        device = dict(basic, id="hw.d3d12va.encode_h264", adapter=0)
        result, = local.differences([dict(device, adapter=1)], {"checks": [device]}, 1.25)
        self.assertEqual(result["status"], "manual")

    def test_hardware_reference_failure_retains_all_operations_and_missing_interfaces(self):
        target = "linux-x64"
        data = features(target)
        data["encoders"].remove("h264_nvenc")
        error = subprocess.TimeoutExpired("ffmpeg", 30, stderr=b"seed timeout")
        with patch.object(local.hardware.subprocess, "run", side_effect=error) as command:
            rows = local.device_checks(self.bin / "ffmpeg", target, data, self.out, True, None)
        command.assert_called_once()
        self.assertEqual(len(rows), len(local.hardware.operations(target)))
        self.assertTrue(all(r["status"] == "failed" for r in rows))
        missing, = [r for r in rows if r["category"] == "build"]
        self.assertEqual(missing["id"], "hw.nvenc.encode")
        self.assertTrue(all("seed timeout" in r["reason"] for r in rows if r["compiled"]))
        summary = local.summarize(rows)["hardware_summary"]
        self.assertEqual(summary["counts"]["unverified"], len(rows))
        self.assertEqual(len(summary["groups"]), 2)

    def test_comparison_and_hardware_diagnostics_do_not_inflate_media_counts(self):
        devices = [dict(scope="hardware", id="hw." + key, status="failed", category="runtime",
                        stage="init", reason="init failed", compiled=True, runtime="unknown")
                   for key in ("nvenc.encode", "cuda.scale", "nvdec.decode")]
        summary = local.summarize([video("clip"), dict(scope="comparison", status="manual"), *devices])
        self.assertEqual(summary["counts"]["media"]["passed"], 1)
        self.assertEqual(summary["counts"]["media"]["failed"], 0)
        self.assertEqual(summary["counts"]["comparison"]["manual"], 1)
        self.assertEqual(summary["hardware_summary"]["counts"]["runtime"], 3)
        self.assertEqual(len(summary["hardware_summary"]["groups"]), 1)

    def test_same_pixel_hash_does_not_hide_quality_or_compatibility_changes(self):
        for name, before, after in [
            ("pix_fmt", "yuv420p", "yuv420p10le"), ("bit_depth", 8, 10), ("bits_per_raw_sample", "12", "10"),
            ("profile", "Main 10", "Main"), ("level", 153, 150), ("color_range", "tv", "pc"),
            ("color_space", "bt2020nc", "bt709"), ("transfer", "smpte2084", "bt709"),
            ("sample_aspect_ratio", "4:3", "1:1"), ("display_aspect_ratio", "16:9", "4:3"),
            ("time_base", "1/30000", "1/1000"), ("chroma_location", "left", "center"),
            ("field_order", "progressive", "tt"), ("coded_height", 1088, 1080),
            ("clip_decoded_sha256", "a" * 64, "b" * 64),
        ]:
            with self.subTest(key=name):
                old = video("original.mov", decoded_sha256="same", **{name: before})
                new = video("renamed.mov", decoded_sha256="same", **{name: after})
                change, = local.differences([new], {"checks": [old]}, 1.25)
                self.assertEqual(change["status"], "manual")
                self.assertIn(name, change["reason"])
                self.assertEqual(change["changes"], [dict(field=name, before=before, after=after)])

    def test_track_and_motion_fields_missing_null_and_path_noise(self):
        old = video("frame", audio_streams=[{"profile": "LC"}], color_range=None, motion=dict(
            profile="Main", decoded_sha256="same", clip="first.mp4", decode_seconds=1),
            tags={"clip": "one"}, decoded=[{"pts_deltas": [[1, 5]]}])
        new = video("frame", audio_streams=[{"profile": "HE-AAC"}], color_primaries="bt2020", motion=dict(
            profile="Main 10", decoded_sha256="same", clip="second.mp4", decode_seconds=1.01),
            tags={"clip": "two"}, decoded=[{"pts_deltas": [[1, 4]]}])
        result, = local.differences([new], {"checks": [old]}, 1.25)
        self.assertEqual(result["status"], "manual")
        self.assertEqual(result["changes"], [
            dict(field="audio_streams[0].profile", before="LC", after="HE-AAC"),
            dict(field="color_primaries", after="bt2020"), dict(field="color_range", before=None),
            dict(field="decoded[0].pts_deltas[0][1]", before=5, after=4),
            dict(field="motion.profile", before="Main", after="Main 10"),
            dict(field="tags.clip", before="one", after="two"),
        ])
        old = video("a", clip="1.mp4", decode_seconds=0.01, motion={"clip": "1-motion.mp4"})
        new = video("b", clip="2.mp4", decode_seconds=0.02, motion={"clip": "2-motion.mp4"})
        change, = local.differences([new], {"checks": [old]}, 1.25)
        self.assertEqual(change["status"], "passed")

    def test_duplicate_inputs_and_added_samples_cannot_conceal_failures(self):
        older = [video("renamed", profile="A"), video("same", profile="B")]
        newer = [video("same", profile="B"), video("different", profile="A"), video("added", digest="c")]
        results = list(local.differences(newer, {"checks": older}, 1.25))
        self.assertEqual([r["status"] for r in results], ["passed", "passed", "uncovered"])
        newer[0]["status"] = "failed"
        results = list(local.differences(newer, {"checks": older}, 1.25))
        self.assertEqual(results[1]["status"], "failed")

    def test_local_baseline_requires_project_and_known_stable_build(self):
        tag = "v9.1-r1"
        identity = dict(repository="example/test", tag=tag, commit="a" * 40, run_id=99, complete=True)
        current = dict(repository="example/test", stable_builds={tag: dict(commit="a" * 40, run_id=99)})
        old = dict(checks=[video("one.jpg", frames=1)], target="linux-x64", version=tag, project_build=identity)
        local.validate_baseline(old, current, "linux-x64")
        for wrong in (dict(repository="other/repo"), dict(commit="b" * 40), dict(run_id=100),
                      dict(tag="v9.1-r2"), dict(complete=False)):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                local.validate_baseline(dict(old, project_build=dict(identity, **wrong)), current, "linux-x64")
        for invalid in (dict(old, project_build=None), dict(old, version="9.1"), dict(old, checks=[]),
                        dict(old, target="macos-arm64")):
            with self.assertRaises(ValueError):
                local.validate_baseline(invalid, current, "linux-x64")
        for missing in (None, dict(current, stable_builds={})):
            with self.assertRaises(ValueError):
                local.validate_baseline(old, missing, "linux-x64")

    def test_verified_project_reports_compare_from_disk_without_services(self):
        (self.media / "input.mov").write_bytes(b"synthetic source")
        runner = local.Runner(self.bin, 5)
        for file in runner.tools.values():
            file.write_bytes(b"fixture")
        binaries = {k: {"sha256": local.digest(v)} for k, v in runner.tools.items()}
        args = SimpleNamespace(media=self.media, out=self.out, bin=self.bin, expect=None, baseline=None,
                               hardware=False, timeout=5, clips=False, version="9.1", slowdown=1.25)
        common = dict(version="9.1", target="linux-x64")

        def stage(rev):
            build = dict(common, commit="c" * 40, tag=f"v9.1-r{rev}")
            release = dict(build, revision=rev, run_id=rev, repository="example/test",
                           targets=sorted(local.package.TARGETS),
                           stable_builds={"v9.1-r1": dict(commit="c" * 40, run_id=1)} if rev > 1 else {})
            tests = dict(common, status="passed", checks=[{"status": "passed"}])
            for key, data in [("release", release), ("build", build), ("tests", tests),
                              ("features", dict(common, binaries=binaries))]:
                (self.root / f"{key}.json").write_text(json.dumps(data))

        def observation(profile):
            return dict(profile=profile, decoded_sha256="unchanged", container="mov", tags={})

        with patch.object(local.Runner, "versions", return_value="9.1"), \
                patch.object(local.Runner, "inspect", side_effect=[observation("Main"), observation("Main 10")]), \
                patch.object(local.verify, "listings", return_value=features("linux-x64")), \
                patch.object(local.platform, "system", return_value="Linux"), \
                patch.object(local.platform, "machine", return_value="x86_64"), contextlib.redirect_stdout(io.StringIO()):
            stage(1)
            self.assertEqual(local.run(args), 0)
            args.baseline, args.out = self.out, self.root / "new"
            with self.assertRaisesRegex(ValueError, "confirmed stable"):
                local.run(args)
            self.assertFalse(args.out.exists())
            stage(2)
            self.assertEqual(local.run(args), 0)
            report = json.loads((args.out / "report.json").read_bytes())
            self.assertEqual(report["baseline"], "v9.1-r1")
            self.assertEqual(report["version"], "v9.1-r2")
            self.assertEqual(report["counts"]["comparison"]["manual"], 1)
            self.assertEqual(report["counts"]["media"]["passed"], 1)
            self.assertFalse(report["options"]["hardware"])
            self.assertEqual(report["hardware_summary"]["counts"]["unverified"],
                             len(local.hardware.operations("linux-x64")))
            comparison, = [r for r in report["checks"] if r["scope"] == "comparison"]
            self.assertEqual(comparison["status"], "manual")
            self.assertEqual(comparison["changes"], [dict(field="profile", before="Main", after="Main 10")])
            page = (args.out / "index.html").read_text(encoding="utf-8")
            for value in ("基线值", "本次值", "Main 10", "待人工确认"):
                self.assertIn(value, page)
            (self.root / "tests.json").write_text(json.dumps(dict(common, status="failed")))
            with self.assertRaisesRegex(ValueError, "core test"):
                local.project_build(self.bin, "v9.1-r2", "linux-x64")

    def test_paired_requires_both_components_and_same_id(self):
        photo = video("still.heic", live_id="ABC", tags={})
        movie = video("movie.mov", live_id="abc", tags={local.IDENTIFIER: "abc"})
        self.assertEqual(list(local.paired([photo, movie]))[0]["status"], "passed")
        photo["actual"]["live_id"] = "DEF"
        self.assertEqual([r["status"] for r in local.paired([photo, movie])], ["uncovered", "uncovered"])

    def test_missing_expectation_fails_and_previous_results_remain(self):
        expected = self.root / "expected.json"
        expected.write_text('{"unavailable.mp4": {"frames": 4}}')
        args = SimpleNamespace(media=self.media, out=self.out, bin=self.bin, expect=expected, baseline=None,
                               hardware=False, timeout=5, clips=False, version="9.1")
        runner = local.Runner(self.bin, 5)
        for file in runner.tools.values():
            file.touch()
        with patch.object(local.Runner, "versions", return_value="9.1"), \
                patch.object(local.verify, "listings", return_value=features("linux-x64")), \
                patch.object(local.platform, "system", return_value="Linux"), \
                patch.object(local.platform, "machine", return_value="x86_64"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local.run(args), 1)
            data = json.loads((self.out / "report.json").read_bytes())
            self.assertEqual(data["counts"]["media"]["failed"], 1)
            with self.assertRaises(ValueError):
                local.run(args)
        self.assertTrue((self.out / "index.html").is_file())

    def test_clip_paths_are_strict(self):
        body = view.observations(dict(actual={"clip": "previews/000001.m4a",
                                            "motion": {"clip": "previews/000002-motion.mp4"}}))
        self.assertIn("<audio controls", body)
        self.assertIn("<video controls", body)
        body = view.observations(dict(actual={"clip": "https://example.org/not-a-clip.mp4"}))
        self.assertNotIn("<video", body)
