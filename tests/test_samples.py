"""Offline tests for public sample checks. No test file or network access required."""

from array import array
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scripts import samples


class SampleTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def test_checked_in_catalog(self):
        records = samples.catalog()
        self.assertEqual(len(records), 19)
        self.assertLess(sum(item["bytes"] for item in records), 6 * 1024 * 1024)
        self.assertEqual({item["audio"] for item in records if "audio" in item},
                         {"aac", "opus", "vorbis", "flac", "mp3"})
        self.assertEqual({item["video"] for item in records if "video" in item},
                         {"mjpeg", "png", "webp", "av1", "hevc", "vp9", "h264"})

    def test_invalid_paths_license_and_category_gaps(self):
        data = json.loads(samples.CATALOG.read_bytes())
        with patch.object(samples, "CATALOG", self.folder / "catalog.json"):
            for key, value in (("file", "../test.png"), ("file", "ROSE.PNG"), ("sha256", "bad")):
                with patch.dict(data["samples"][0], {key: value}), self.assertRaises(ValueError):
                    samples.CATALOG.write_text(json.dumps(data), encoding="utf-8")
                    samples.catalog()
            with patch.dict(data["sources"]["skimage"], {"license": ""}), self.assertRaisesRegex(ValueError, "license"):
                samples.CATALOG.write_text(json.dumps(data), encoding="utf-8")
                samples.catalog()
            data["samples"] = [item for item in data["samples"] if item["check"] != "public.grid"]
            samples.CATALOG.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "category"):
                samples.catalog()

    def test_hashes_download_and_cached_data_before_decode(self):
        record = dict(file="test.jpg", url="https://example.org/test.jpg", bytes=3,
                      sha256=hashlib.sha256(b"abc").hexdigest())
        path = self.folder / record["file"]
        with patch.object(samples, "catalog", return_value=[record]), \
             patch.object(samples.upstream, "download", side_effect=lambda u, p, n: p.write_bytes(b"bad")) as get:
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                samples.fetch(self.folder)
            self.assertFalse(path.exists())
            path.write_bytes(b"abc")
            with patch.object(samples, "print", create=True):
                samples.fetch(self.folder)
            path.write_bytes(b"xxx")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                samples.fetch(self.folder)
            get.assert_called_once()

    def test_video_rejects_wrong_order_frame_count_and_dimensions(self):
        suite = Mock()
        first, last = "a" * 64, "b" * 64
        record = dict(video="hevc", frames=[2], pixels=[hashlib.sha256((first + last).encode()).hexdigest()],
                      display="80x60")

        def run(dims, frames):
            header = f"#dimensions 0: {dims}\n"
            suite.ff.return_value = (header + "".join(f"0, 0, 0, 1, 7200, {h}\n" for h in frames)).encode()
            samples.frames(suite, Path("clip"), record, 0)

        run("80x60", [first, last])
        for dims, frames in [("60x80", [first, last]), ("80x60", [first]), ("80x60", [last, first])]:
            with self.assertRaises(ValueError):
                run(dims, frames)

    def test_audio_rejects_silence_bad_duration_and_swapped_channels(self):
        rate = 8000
        record = dict(file="lr.mp3", rate=rate, hz=[440, 880], seconds=1)

        def stereo(hz):
            return array("h", (int(3200 * math.sin(math.tau * f * t / rate))
                               for t in range(rate) for f in hz)).tobytes()

        raw = stereo(record["hz"])
        samples.tones(raw, record)
        for bad in [bytes(len(raw)), raw[:-4], stereo([880, 440])]:
            with self.assertRaises(ValueError):
                samples.tones(bad, record)

    def test_exif_coordinate_conversion(self):
        result = samples.coordinates({
            "GPSInfo/GPSLatitude": " 51:1 , 28:1, 1002:25 ", "GPSInfo/GPSLatitudeRef": "N",
            "GPSInfo/GPSLongitude": "0:1, 0:1, 27:5", "GPSInfo/GPSLongitudeRef": "W",
            "GPSInfo/GPSAltitude": "46:1", "GPSInfo/GPSAltitudeRef": " 0",
        })
        self.assertEqual(result, (51.4778, -0.0015, 46.0))

    def test_bad_input_requires_specific_failure(self):
        suite = Mock()
        args = (suite, Path("broken-truncated.heic"), {"reject": "truncated packet"})
        suite.ff.side_effect = ValueError("corrupt input packet")
        samples.verify_sample(*args)
        suite.ff.side_effect = ValueError("Unknown decoder")
        with self.assertRaisesRegex(ValueError, "unrelated"):
            samples.verify_sample(*args)
        suite.ff.side_effect = None
        with self.assertRaisesRegex(ValueError, "accepted"):
            samples.verify_sample(*args)
