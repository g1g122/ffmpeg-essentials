"""Offline checks for the media parameters retained in local reports."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import local


def video(index, **fields):
    return dict(index=index, codec_type="video", codec_name="hevc", width=1920, height=1080,
                disposition={}, **fields)


class MediaFieldTests(unittest.TestCase):
    def test_depth_uses_declared_precision_before_pixel_storage(self):
        for value in ("12", 12):
            data = local.describe_video(video(0, pix_fmt="gray16be", bits_per_raw_sample=value), [])
            self.assertEqual(data["bit_depth"], 12)
            self.assertEqual(data["bits_per_raw_sample"], value)

    def test_component_depth_is_not_bits_per_pixel_or_chroma_subsampling(self):
        for fmt, depth in [("yuvj420p", 8), ("yuva444p10be", 10), ("gbrp12le", 12), ("nv12", 8),
                           ("p010le", 10), ("p212be", 12), ("rgb24", 8), ("rgba64be", 16), ("xv30le", 10),
                           ("x2rgb10le", 10), ("gray", 8), ("gbrapf32le", 32), ("bayer_bggr16be", 16)]:
            with self.subTest(fmt=fmt):
                self.assertEqual(local.video_bit_depth(dict(pix_fmt=fmt, bits_per_raw_sample="0")), depth)
        for fmt in (None, "rgb565le", "unrecognized24", "yuv420p99"):
            self.assertNotIn("bit_depth", local.describe_video(video(0, pix_fmt=fmt, bits_per_raw_sample="N/A"), []))

    def inspect(self, streams, groups=()):
        info = dict(format=dict(format_name="mov", duration="1.0"), streams=streams, stream_groups=groups)
        runner = local.Runner(Path("."), 1)
        decoded = [dict(kind="video", width=1920, height=1080, count=1), dict(kind="audio", count=48000)]
        with patch.object(runner, "run", side_effect=[json.dumps(info), "{}", b"", b""]), \
                patch.object(local, "read_hashes", return_value=(decoded, "hash")), \
                patch.object(local, "digest", return_value="png"):
            return runner.inspect(Path("sample.mov"), Path("preview.png"))

    def test_main_and_alternate_tracks_keep_their_own_parameters(self):
        main = video(2, pix_fmt="yuv420p10le", coded_height=1088, profile="Main 10", level=153,
                     chroma_location="left", color_range="tv", sample_aspect_ratio="4:3",
                     display_aspect_ratio="64:27", duration="0.99", tags={"title": "main"})
        main["disposition"]["default"] = 1
        other = video(0, pix_fmt="yuv420p", profile="Main", extradata="private",
                      side_data_list=[dict(rotation=90)], tags={"title": "alternate"})
        cover = video(1)
        cover["disposition"]["attached_pic"] = 1
        audio = dict(index=3, codec_type="audio", codec_name="flac", channels=2, sample_rate="48000",
                     sample_fmt="s32", bits_per_raw_sample="24", extradata="private")
        data = self.inspect([other, cover, main, audio])
        local.compare_fields(dict(video_tracks=2, video_stream_index=2, stream_height=1080, coded_height=1088,
                                  stream_duration="0.99", duration="1.0", bit_depth=10, profile="Main 10",
                                  level=153, chroma_location="left", color_range="tv", sample_aspect_ratio="4:3",
                                  display_aspect_ratio="64:27", stream_tags={"title": "main"}), data)
        alternate, = data["extra_video_streams"]
        local.compare_fields(dict(video_stream_index=0, bit_depth=8, profile="Main",
                                  stream_tags={"title": "alternate"}, rotation=90), alternate)
        local.compare_fields(dict(index=3, sample_fmt="s32", bits_per_raw_sample="24"), data["audio_streams"][0])
        self.assertNotIn("extradata", json.dumps(data))

    def test_heif_tiles_are_not_repeated_as_extra_video_tracks(self):
        group = dict(type="Tile Grid", index=0, components=[dict(width=1920, height=1080, nb_tiles=2)])
        data = self.inspect([video(0), video(1)], [group])
        self.assertEqual(data["tiles"], 2)
        self.assertNotIn("extra_video_streams", data)
