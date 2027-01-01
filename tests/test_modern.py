"""Check modern media assertions without requiring an FFmpeg installation."""

import unittest
from unittest.mock import Mock

from scripts import modern


class ModernMedia(unittest.TestCase):
    def test_timestamps_distinguish_vfr_from_duplicate_or_missing_frames(self):
        stream = {"time_base": "1/15360", "avg_frame_rate": "240/1"}
        fast = [{"pts": 64 * i} for i in range(4)]
        modern.check_times(stream, fast, 240, [0, 1, 2, 3])
        with self.assertRaisesRegex(ValueError, "reported frame rate"):
            modern.check_times(dict(stream, avg_frame_rate="239/1"), fast, 240, [0, 1, 2, 3])
        vfr = [{"pts": t} for t in (0, 512, 1536, 2048)]
        modern.check_times(stream, vfr, 30, [0, 1, 3, 4])
        for wrong in (vfr[:-1], vfr[:2] + vfr[1:3], fast):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "presentation times"):
                modern.check_times(stream, wrong, 30, [0, 1, 3, 4])

    def test_main10_and_color_tags(self):
        stream = {"codec_name": "hevc", "profile": "Main 10", "pix_fmt": "yuv420p10le",
                  "color_range": "tv", "color_space": "bt2020nc", "color_primaries": "bt2020",
                  "color_transfer": "smpte2084"}
        modern.check_main10(stream)
        modern.check_color(stream, "bt2020nc", "bt2020", "smpte2084")
        with self.assertRaisesRegex(ValueError, "Main 10"):
            modern.check_main10(dict(stream, pix_fmt="yuv420p"))
        with self.assertRaisesRegex(ValueError, "color tags"):
            modern.check_color(stream, "bt2020nc", "bt2020", "arib-std-b67")

    def test_tonemap_tolerance_rejects_wrong_transfer_clipping_and_color_casts(self):
        def yuv(levels, chroma=128):
            row = b"".join(bytes([level]) * 16 for level in levels)
            return row * 64 + bytes([chroma]) * (128 * 64 // 2)

        pq = modern.SDR_LEVELS["smpte2084"]
        hlg = modern.SDR_LEVELS["arib-std-b67"]
        modern.check_sdr(yuv(hlg), "arib-std-b67")
        modern.check_sdr(yuv([y + 2 for y in pq], 127), "smpte2084")
        for bad in (yuv(hlg), yuv([min(y, 190) for y in pq]), yuv(pq, 140), yuv(pq)[:-1],
                    yuv([y // 4 for y in modern.RAMP])):
            with self.assertRaises(ValueError):
                modern.check_sdr(bad, "smpte2084")

    def test_damage_requires_a_clean_parse_failure(self):
        suite = Mock()
        for code in (1, 183, 3199971767):
            suite.run.side_effect = ValueError(f"ffmpeg exited {code}: moov atom not found")
            modern.expect_rejection(suite, "ffmpeg")
        for result in (None, ValueError("ffmpeg exited 1: No such file"),
                       ValueError("ffmpeg exited -11: moov atom not found"),
                       ValueError("ffmpeg exited 3221225477: moov atom not found")):
            suite.run.side_effect = result
            with self.subTest(result=result), self.assertRaises(ValueError):
                modern.expect_rejection(suite, "ffmpeg")
