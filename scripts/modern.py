"""Synthetic timing, HDR, orientation and error-handling tests for verify.Suite."""

import json
import re
import struct
from datetime import datetime
from fractions import Fraction

CHECKS = {
    "uhd": "UHD 3840x2160 HEVC Main 10 at 60 fps",
    "high_fps": "H.264 at 240 fps",
    "vfr": "variable frame durations and non-square pixels",
    "hdr10": "lossless 10-bit HDR10, mastering metadata and SDR tone mapping",
    "hlg": "lossless 10-bit HLG and SDR tone mapping",
    "rotation": "MOV rotation, creation time, location and portrait thumbnail",
    "damaged": "reject a truncated MP4 in both tools",
}

# For tagged PQ or HLG input. Map a 1000-nit peak to a 100-nit SDR display.
SDR_FILTER = (
    "zscale=transfer=linear:npl=100,format=gbrpf32le,zscale=primaries=bt709,"
    "tonemap=tonemap=hable:peak=10:desat=0,"
    "zscale=transfer=bt709:matrix=bt709:range=limited,format=yuv420p,"
    "sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,"
    "sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL"
)
MAIN10 = ("-c:v", "libx265", "-preset", "ultrafast", "-profile:v", "main10", "-tag:v", "hvc1")
X265 = "pools=none:frame-threads=1:log-level=error"
AVC = ("-c:v", "libx264", "-preset", "ultrafast")
RAMP = (64, 145, 239, 329, 416, 507, 603, 723)
# Independent reference for neutral 10-bit video levels. Decode PQ or HLG
# (system gamma 1.2), then use 16 + 219 * (Hable(L / 100) / Hable(10))^(1/2.4).
SDR_LEVELS = {
    "smpte2084": (16, 29, 47, 73, 107, 150, 195, 235),
    "arib-std-b67": (16, 37, 61, 83, 104, 124, 147, 182),
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def probe(suite, path):
    data = json.loads(suite.run("ffprobe", "-select_streams", "v:0", "-show_streams",
                                "-show_frames", "-show_format", "-of", "json", path))
    require(len(data.get("streams", [])) == 1 and data.get("frames"), f"{path}: no decoded video")
    return data["streams"][0], data["frames"], data["format"].get("tags", {})


def check_times(stream, frames, rate, ticks):
    # Integer PTS and rational time bases avoid rounding errors at high rates.
    pts = [frame["pts"] * Fraction(stream["time_base"]) for frame in frames]
    require(pts == [Fraction(tick, rate) for tick in ticks], f"unexpected presentation times: {pts}")
    if ticks == list(range(len(ticks))):
        require(Fraction(stream["avg_frame_rate"]) == rate, "wrong reported frame rate")


def check_main10(stream):
    require((stream["codec_name"], stream["profile"], stream["pix_fmt"]) ==
            ("hevc", "Main 10", "yuv420p10le"), "HEVC Main 10 required")


def check_color(frame, space, primaries, transfer):
    tags = tuple(frame.get(key) for key in ("color_range", "color_space", "color_primaries",
                                            "color_transfer"))
    require(tags == ("tv", space, primaries, transfer), f"unexpected color tags: {tags}")


def check_sdr(raw, transfer):
    require(len(raw) == 128 * 64 * 3 // 2, "wrong SDR frame size")
    # Lossless AVC keeps each strip constant. Allow two codes for SIMD rounding.
    for i, expected in enumerate(SDR_LEVELS[transfer]):
        strip = [raw[offset + i * 16 + 8] for offset in range(0, 128 * 64, 128)]
        require(max(abs(y - expected) for y in strip) <= 2,
                f"{transfer} strip {i}: expected Y={expected}, got {min(strip)}..{max(strip)}")
    require(max(abs(c - 128) for c in raw[128 * 64:]) <= 2, "neutral ramp acquired a color cast")


def hdr(suite, transfer):
    src, dst = f"{transfer}.mp4", f"{transfer}-sdr.mp4"
    # The nonmultiples of four expose accidental 8-bit truncation.
    row = b"".join(struct.pack("<H", y) * 16 for y in RAMP)
    frame = row * 64 + struct.pack("<H", 512) * (128 * 64 // 2)
    (suite.work / f"{transfer}.yuv").write_bytes(frame * 2)
    params = f"{X265}:lossless=1:colorprim=bt2020:colormatrix=bt2020nc:transfer={transfer}"
    if transfer == "smpte2084":
        params += (":hdr10=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)"
                   "WP(15635,16450)L(10000000,1):max-cll=1000,400")
    suite.ff("-f", "rawvideo", "-pixel_format", "yuv420p10le", "-video_size", "128x64",
             "-i", f"{transfer}.yuv", *MAIN10, "-x265-params", params, "-color_primaries",
             "bt2020", "-colorspace", "bt2020nc", "-color_trc", transfer, "-color_range", "tv", src)
    stream, frames, _ = probe(suite, src)
    check_main10(stream)
    check_color(frames[0], "bt2020nc", "bt2020", transfer)
    require(suite.ff("-i", src, "-f", "rawvideo", "-") == frame * 2,
            f"{src}: lossless 10-bit round trip changed pixels")
    if transfer == "smpte2084":
        metadata = {d["side_data_type"]: d for d in frames[0]["side_data_list"]}
        display = metadata["Mastering display metadata"]
        light = metadata["Content light level metadata"]
        require(Fraction(display["max_luminance"]) == 1000 and
                Fraction(display["min_luminance"]) == Fraction(1, 10000) and
                (light["max_content"], light["max_average"]) == (1000, 400),
                "incorrect mastering luminance, MaxCLL or MaxFALL")

    suite.ff("-i", src, "-vf", SDR_FILTER, *AVC, "-qp", "0", dst)
    stream, frames, _ = probe(suite, dst)
    require(stream["pix_fmt"] == "yuv420p" and len(frames) == 2, f"{dst}: expected two 8-bit frames")
    for decoded in frames:
        check_color(decoded, "bt709", "bt709", "bt709")
        require(not any(d["side_data_type"] in ("Mastering display metadata", "Content light level metadata")
                        for d in decoded.get("side_data_list", [])), "stale HDR metadata after tone mapping")
    check_sdr(suite.ff("-i", dst, "-frames:v", "1", "-f", "rawvideo", "-"), transfer)


def rotation(suite):
    location = "com.apple.quicktime.location.ISO6709"
    stamp, gps = "2024-02-29T12:34:56Z", "+31.2304+121.4737/"
    suite.ff("-display_rotation:v:0", "90", "-i", "vfr.mp4", "-c", "copy", "-movflags",
             "use_metadata_tags", "-metadata", f"creation_time={stamp}", "-metadata",
             f"{location}={gps}", "portrait.mov")
    stream, frames, tags = probe(suite, "portrait.mov")
    check_times(stream, frames, 30, [0, 1, 3, 4, 6, 7, 9, 10])
    require(tags.get(location) == gps and
            datetime.fromisoformat(stream["tags"]["creation_time"]) == datetime.fromisoformat(stamp),
            "MOV creation time or ISO 6709 location changed")
    require(any(d.get("rotation") == 90 for d in stream.get("side_data_list", [])),
            "missing 90-degree display matrix")
    # Compare the decoded luma plane to an independent counterclockwise rotation.
    before = suite.ff("-i", "vfr.mp4", "-frames:v", "1", "-f", "rawvideo", "-")
    after = suite.ff("-i", "portrait.mov", "-frames:v", "1", "-f", "rawvideo", "-")
    expected = b"".join(before[x:160 * 96:160] for x in range(159, -1, -1))
    require(after[:160 * 96] == expected, "autorotation changed pixel values or direction")
    suite.ff("-i", "portrait.mov", "-frames:v", "1", "portrait.png")
    suite.probe("portrait.png", "png", size=(96, 160))


def expect_rejection(suite, tool, *args):
    try:
        suite.run(tool, *args)
    except ValueError as error:
        # AVERROR_INVALIDDATA is returned modulo 2^8 on POSIX and 2^32 on Windows.
        # An unrelated failure or a process crash must still fail this test.
        match = re.match(rf"{tool} exited (\d+):", str(error))
        if match and int(match[1]) in (1, 183, 3199971767) and "moov atom not found" in str(error):
            return
        raise
    raise ValueError(f"{tool} accepted a truncated MP4")


def media(suite):
    with suite.check("uhd"):
        suite.ff("-f", "lavfi", "-i", "testsrc2=s=3840x2160:r=60", "-frames:v", "4",
                 "-pix_fmt", "yuv420p10le", *MAIN10, "-x265-params",
                 f"{X265}:bframes=0:rc-lookahead=0", "uhd.mp4")
        stream, frames, _ = probe(suite, "uhd.mp4")
        check_main10(stream)
        require((stream["width"], stream["height"]) == (3840, 2160), "incorrect UHD dimensions")
        check_times(stream, frames, 60, [0, 1, 2, 3])
        raw = suite.ff("-i", "uhd.mp4", "-vf", "scale=160:90,format=gray",
                       "-fps_mode", "passthrough", "-f", "rawvideo", "-")
        size = 160 * 90
        require(len(raw) == 4 * size and len({raw[i:i + size] for i in range(0, len(raw), size)}) == 4,
                "expected four distinct UHD thumbnails")

    with suite.check("high_fps"):
        suite.ff("-f", "lavfi", "-i", "testsrc2=s=160x96:r=240", "-frames:v", "24", *AVC, "fast.mp4")
        stream, frames, _ = probe(suite, "fast.mp4")
        check_times(stream, frames, 240, list(range(24)))

    with suite.check("vfr"):
        suite.ff("-f", "lavfi", "-i", "testsrc2=s=160x96:r=30", "-frames:v", "8", "-vf",
                 "setpts=N+floor(N/2),setsar=4/3", "-fps_mode", "vfr", *AVC, "vfr.mp4")
        stream, frames, _ = probe(suite, "vfr.mp4")
        check_times(stream, frames, 30, [0, 1, 3, 4, 6, 7, 9, 10])
        require((stream["sample_aspect_ratio"], stream["display_aspect_ratio"]) == ("4:3", "20:9"),
                "incorrect sample or display aspect ratio")

    with suite.check("hdr10"):
        hdr(suite, "smpte2084")
    with suite.check("hlg"):
        hdr(suite, "arib-std-b67")
    with suite.check("rotation"):
        rotation(suite)
    with suite.check("damaged"):
        source = (suite.work / "vfr.mp4").read_bytes()
        (suite.work / "damaged.mp4").write_bytes(source[:source.rindex(b"moov") - 4])
        expect_rejection(suite, "ffprobe", "-show_streams", "-of", "json", "damaged.mp4")
        expect_rejection(suite, "ffmpeg", "-i", "damaged.mp4", "-f", "null", "-")
