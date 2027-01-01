"""Private, read-only media checks. This command never runs in a release workflow."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import tempfile
import time

if __package__:
    from . import hardware, modern, package, photos, quality, verify, view
else:
    import hardware
    import modern
    import package
    import photos
    import quality
    import verify
    import view

ROOT = Path(__file__).resolve().parents[1]
EXTENSIONS = set(("jpg jpeg jpe jfif png apng gif webp avif avifs heic heics heif hif heifs tif tiff bmp "
                  "jxl dng cr2 cr3 nef arw raf mov mp4 m4v mkv webm avi flv mpeg mpg m2ts mts ts 3gp 3g2 "
                  "h264 h265 hevc av1 ivf m4a m4b mp3 aac ogg oga ogv opus flac wav aif aiff caf wma "
                  "wmv mka ac3 eac3 alac amr").split())
# No playlists, network protocols, concat demuxer, external data references or devices.
FORMATS = ("image2,image2pipe,jpeg_pipe,png_pipe,bmp_pipe,tiff_pipe,webp_pipe,jpegxl_pipe,apng,gif,"
           "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,flv,mpeg,mpegts,hevc,h264,av1,ivf,mjpeg,"
           "aac,flac,mp3,ogg,wav,aiff,caf,asf,ac3,eac3,amr")
INPUT = ("-protocol_whitelist", "file", "-format_whitelist", FORMATS)
IDENTIFIER = "com.apple.quicktime.content.identifier"


class Rejected(ValueError):
    """The media demuxer or decoder rejected the input."""


def digest(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def linked(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0)
                                     & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def scan(folder):
    for root, dirs, names in os.walk(folder, followlinks=False, onerror=raise_os_error):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not linked(Path(root) / d))
        for name in sorted(names):
            path = Path(root) / name
            if name.startswith(".") or linked(path) or not path.is_file():
                continue
            if path.suffix.lower()[1:] not in EXTENSIONS:
                with path.open("rb") as f:
                    start = f.read(16)
                if not (start[4:8] == b"ftyp" or start.startswith(
                        (b"\xff\xd8", b"\x89PNG", b"OggS", b"fLaC", b"RIFF", b"\x1aE\xdf\xa3", b"ID3"))):
                    continue
            yield path


def raise_os_error(error):
    raise error


def check_paths(media, out, folder):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise ValueError("Private media checks are disabled on GitHub Actions")
    if os.name == "nt" and any(str(p).startswith("\\\\") for p in (media, out, folder)):
        raise ValueError("Use local paths instead of UNC shares")
    if out.is_symlink() or (os.name == "nt" and any(linked(p) for p in out.absolute().parents if p.exists())):
        raise ValueError("Refusing a linked output directory")
    media, out, folder = (p.resolve() for p in (media, out, folder))
    if os.name == "nt" and any(str(p).startswith("\\\\") for p in (media, out, folder)):
        raise ValueError("Refusing redirected network shares")
    if not media.is_dir() or not folder.is_dir():
        raise ValueError("Expected an existing media directory and bin directory")
    if out.exists() or out.is_relative_to(media) or media.is_relative_to(out) or out.is_relative_to(folder):
        raise ValueError("Use a new output directory outside the originals and bin directory")
    if out.is_relative_to(ROOT) and not out.is_relative_to(ROOT / ".work"):
        raise ValueError("Keep private reports outside the project or under .work/")
    return media, out, folder


def compare_fields(expected, actual, prefix=""):
    """Nested keys specify a subset. Arrays and scalars must match exactly."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        for k, value in expected.items():
            if k not in actual:
                raise ValueError(f"missing expected field {prefix}{k}")
            compare_fields(value, actual[k], prefix + k + ".")
    elif actual != expected or isinstance(actual, bool) != isinstance(expected, bool):
        raise ValueError(f"{prefix.rstrip('.')}: expected {expected!r}, got {actual!r}")


def identify(folder, binaries, token, target):
    """Use the downstream revision only when the package names both tested binaries."""
    build_path = folder.parent / "build.json"
    features_path = folder.parent / "features.json"
    if not (build_path.is_file() and features_path.is_file()):
        return token
    build = json.loads(build_path.read_bytes())
    features = json.loads(features_path.read_bytes())
    version = build["version"]
    if (target != build["target"] or target != features["target"] or features["version"] != version
            or not re.fullmatch(rf"v{re.escape(version)}-r[1-9][0-9]*", build["tag"])
            or not re.match(rf"n?{re.escape(version)}(?:-|$)", token)
            or any(features["binaries"][k]["sha256"] != v for k, v in binaries.items())):
        raise ValueError("Release metadata and local binaries do not match")
    return build["tag"]


def project_build(folder, version, target):
    """Check the release tag, build commit and recorded core test results."""
    root = folder.parent
    if not all((root / name).is_file() for name in ("release.json", *package.REPORTS)):
        return None
    release, build, tests = (package.read(root / name) for name in ("release.json", "build.json", "tests.json"))
    package.check_plan(release)
    if (release["tag"] != version or release["commit"] != build["commit"] or target not in release["targets"]
            or tests["target"] != target or tests["version"] != release["version"] or tests["status"] != "passed"
            or not tests["checks"] or any(row["status"] != "passed" for row in tests["checks"])):
        raise ValueError("Release metadata or core test evidence does not match this project build")
    return release


def validate_baseline(previous, release, target):
    """Only official stable releases known at build time may serve as a baseline."""
    if not release:
        raise ValueError("Comparisons require an extracted FFmpeg Essentials project package")
    old = previous.get("project_build")
    published = release.get("stable_builds", {}).get(previous["version"])
    if not published:
        raise ValueError("Baseline is not a confirmed stable release in this build's release history")
    if (not old or old.get("repository") != release["repository"] or old.get("tag") != previous["version"]
            or previous.get("target") != target or old.get("complete") is not True
            or old.get("commit") != published["commit"]
            or ("run_id" in published and old.get("run_id") != published["run_id"])):
        raise ValueError("Baseline must be from the same repository, stable build and target")
    if not any(row.get("scope") == "media" and row.get("status") == "passed"
               and row.get("sha256") and row.get("actual") for row in previous["checks"]):
        raise ValueError("Baseline has no successfully checked media")


def video_bit_depth(stream):
    """Bits per colour component. Leave unknown or mixed-depth formats unspecified."""
    raw = str(stream.get("bits_per_raw_sample", ""))
    if re.fullmatch(r"[0-9]{1,2}", raw) and 0 < int(raw) <= 64:
        return int(raw)
    fmt = re.sub(r"(?:le|be)$", "", stream.get("pix_fmt") or "")
    if fmt in ("monob", "monow"):
        return 1
    if fmt in ("rgb24", "bgr24", "rgba", "bgra", "argb", "abgr", "rgb0", "bgr0", "0rgb", "0bgr",
               "nv12", "nv21", "nv16", "nv24", "nv42", "yuyv422", "uyvy422", "yvyu422", "uyyvyy411"):
        return 8
    if fmt in ("rgb48", "bgr48", "rgba64", "bgra64", "ayuv64", "xv48"):
        return 16
    if fmt in ("xv30", "v210"):
        return 10
    if fmt == "xv36":
        return 12
    # Planar 8-bit names omit the depth. P010/P210 and similar formats store 10 bits in 16.
    match = re.fullmatch(r"(?:yuv[aj]?(?:410|411|420|422|440|444)p|gbra?p|gray)(8|9|10|12|14|16)?", fmt)
    if match:
        return int(match[1] or 8)
    match = re.fullmatch(r"(?:p[024]|y[24]|x2rgb|x2bgr|xyz|ya|bayer_[rgb]{4}|(?:gray|gbra?p|rgba?)f)"
                         r"(8|10|12|14|16|32)", fmt)
    if match:
        return int(match[1])


def describe_video(stream, side):
    result = dict(video_codec=stream["codec_name"], stream_width=stream["width"], stream_height=stream["height"],
                  coded_width=stream.get("coded_width") or stream["width"],
                  coded_height=stream.get("coded_height") or stream["height"], stream_tags=stream.get("tags", {}))
    if "index" in stream:
        result["video_stream_index"] = stream["index"]
    if "duration" in stream:
        result["stream_duration"] = stream["duration"]
    if depth := video_bit_depth(stream):
        result["bit_depth"] = depth
    for key in ("pix_fmt", "color_space", "color_range", "color_primaries", "color_transfer",
                "avg_frame_rate", "r_frame_rate", "sample_aspect_ratio", "display_aspect_ratio",
                "time_base", "start_time", "profile", "level", "codec_tag_string", "bits_per_raw_sample",
                "chroma_location", "field_order", "alpha_mode", "bit_rate", "nb_frames", "has_b_frames", "refs"):
        if key in stream:
            result["transfer" if key == "color_transfer" else key] = stream[key]
    for item in side:
        kind = item.get("side_data_type", "")
        if "rotation" in item:
            result["rotation"] = item["rotation"]
        if "displaymatrix" in item:
            result["matrix"] = item["displaymatrix"]
        if "dv_profile" in item or "DOVI" in kind or "Dolby Vision" in kind:
            result.setdefault("dolby", {}).update({k: v for k, v in item.items()
                                                   if k.startswith("dv_") or k.endswith("_present_flag")})
        if "Mastering display" in kind or "Content light" in kind:
            result.setdefault("hdr_metadata", {})[kind] = item
    return result


def tone_map(data):
    """Use HDR10/HLG-compatible base layers only, never claim RPU processing."""
    transfer = data.get("transfer")
    if "dolby" in data:
        dovi = data["dolby"]
        if not (dovi.get("dv_profile") == 8 and
                {1: "smpte2084", 4: "arib-std-b67"}.get(dovi.get("dv_bl_signal_compatibility_id")) == transfer):
            return False
    return (transfer in ("smpte2084", "arib-std-b67") and data.get("color_primaries") == "bt2020"
            and data.get("color_space") == "bt2020nc")


def read_hashes(path):
    """Count all decoded frames/samples, including extra tracks, without retaining media."""
    streams, last, deltas = {}, {}, defaultdict(Counter)
    content = hashlib.sha256()
    with path.open(encoding="utf-8") as data:
        for line in data:
            if not line.startswith("#software"):
                content.update(line.encode())
            if line.startswith("#media_type "):
                idx, kind = line[12:].strip().split(": ")
                streams[int(idx)] = {"kind": kind, "count": 0}
            elif line.startswith("#dimensions "):
                idx, size = line[12:].strip().split(": ")
                w, h = map(int, size.split("x"))
                streams[int(idx)].update(width=w, height=h)
            elif not line.startswith("#") and line.strip():
                values = line.split(",")
                idx = int(values[0])
                if int(values[4]) <= 0 or not re.fullmatch(r"[a-f0-9]{64}", values[5].strip()):
                    raise ValueError("empty or invalid decoded packet")
                item = streams[idx]
                if item["kind"] == "video":
                    item["count"] += 1
                    if values[2].strip().lstrip("-").isdigit():
                        pts = int(values[2])
                        if idx in last:
                            deltas[idx][pts - last[idx]] += 1
                        last[idx] = pts
                else:
                    item["count"] += int(values[3])
    if not streams or any(s["count"] <= 0 for s in streams.values()):
        raise ValueError("no decoded frame or empty track")
    for idx in deltas:
        streams[idx]["pts_deltas"] = [list(pair) for pair in deltas[idx].most_common(8)]
    return list(streams.values()), content.hexdigest()


class Runner:
    def __init__(self, folder, timeout, clips=False):
        self.clips = clips
        suffix = ".exe" if os.name == "nt" else ""
        self.tools = {tool: folder / (tool + suffix) for tool in ("ffmpeg", "ffprobe")}
        self.timeout = timeout
        self.work = folder
        self.env = os.environ.copy()
        self.env.pop("FFREPORT", None)
        self.env["LC_ALL"] = "C"

    def run(self, tool, *args):
        opts = ("-nostdin", "-n", "-xerror", "-abort_on", "empty_output") if tool == "ffmpeg" else ()
        result = subprocess.run([self.tools[tool], "-hide_banner", "-v", "error", *opts, *args],
                                cwd=self.work, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=self.timeout, env=self.env)
        if result.returncode:
            message = result.stderr.decode(errors="replace").strip()[:1200]
            if result.returncode in (183, -1094995529, 3199971767) or re.search(
                    r"invalid data found|corrupt input packet|moov atom not found|partial file|"
                    r"unexpected end of file|error while decoding", message, re.I):
                raise Rejected(message)
            raise ValueError(f"{tool} exit {result.returncode}: {message}")
        return result.stdout

    def versions(self):
        versions = [self.run(tool, "-version").decode().splitlines()[0].split()[2] for tool in self.tools]
        if versions[0] != versions[1]:
            raise ValueError("FFmpeg and FFprobe versions differ")
        return versions[0]

    def clip(self, path, dest, media, index):
        """Optional short preview. Re-decode it before offering it for review."""
        options = ["-map_metadata", "-1", "-map_chapters", "-1", "-t", "3"]
        if index is not None:
            chain = (modern.SDR_FILTER + "," if media.get("tone_map") else "")
            chain += "scale=720:720:force_original_aspect_ratio=decrease:force_divisible_by=2:reset_sar=1"
            options += ["-map", f"0:{index}", "-vf", chain, "-c:v", "libx264", "-preset", "veryfast",
                        "-pix_fmt", "yuv420p", "-fps_mode", "vfr"]
        if media["audio_tracks"]:
            options += ["-map", "0:a:0", "-c:a", "aac", "-ac", "2", "-ar", "48000"]
        self.run("ffmpeg", *INPUT, "-i", path, *options, dest)
        hashes = self.work / "clip.sha256"
        self.run("ffmpeg", *INPUT, "-i", dest, "-map", "0", "-f", "framehash", hashes)
        _, checksum = read_hashes(hashes)
        return checksum

    def inspect(self, path, preview):
        info = json.loads(self.run("ffprobe", *INPUT, "-show_streams", "-show_format",
                                   "-show_stream_groups", "-of", "json", "-i", path))
        fmt = info["format"]
        streams = info.get("streams", [])
        video = [s for s in streams if s["codec_type"] == "video" and not s["disposition"].get("attached_pic")]
        audio = [s for s in streams if s["codec_type"] == "audio"]
        if not video and not audio:
            raise Rejected("no video, image or audio")
        grids = [g for g in info.get("stream_groups", []) if g.get("type") == "Tile Grid"]
        actual = dict(container=fmt["format_name"], tags=fmt.get("tags", {}), duration=fmt.get("duration"),
                      video_tracks=len(video), audio_tracks=len(audio))
        if audio:
            actual.update(audio_codec=audio[0]["codec_name"], sample_rate=int(audio[0]["sample_rate"]),
                          channels=audio[0]["channels"])
            keys = ("index", "codec_name", "codec_tag_string", "profile", "channels", "channel_layout",
                    "sample_rate", "sample_fmt", "bits_per_sample", "bits_per_raw_sample", "bit_rate",
                    "tags", "time_base", "start_time", "duration", "nb_frames")
            actual["audio_streams"] = [{k: s[k] for k in keys if k in s} for s in audio]
        mapping, selection = [], []
        if video:
            main = max(video, key=lambda s: (s["disposition"].get("default", 0), s["width"] * s["height"]))
            index = main["index"]
            side = list(main.get("side_data_list", []))
            if grids:
                group = max(grids, key=lambda g: (g.get("disposition", {}).get("default", 0),
                                                  g["components"][0]["width"] * g["components"][0]["height"]))
                grid = group["components"][0]
                actual["tiles"] = grid["nb_tiles"]
                side += group.get("side_data_list", [])
                if grid["nb_tiles"] > 1:
                    reference = f"[0:g:{group['index']}]"
                    mapping = ["-filter_complex", reference + "null[v]", "-map", "[v]"]
            if not mapping:
                extra = [s for s in video if s != main]
                if extra:
                    actual["extra_video_streams"] = [describe_video(s, s.get("side_data_list", [])) for s in extra]
                mapping = [a for s in [main] + extra for a in ("-map", f"0:{s['index']}")]
            first = json.loads(self.run("ffprobe", *INPUT, "-select_streams", str(index), "-read_intervals",
                                        "%+#8", "-show_frames", "-of", "json", "-i", path)).get("frames", [])
            if first:
                actual["frame_tags"] = first[0].get("tags", {})
                side += first[0].get("side_data_list", [])
            actual.update(describe_video(main, side))
            filters = []
            if tone_map(actual):
                filters.append(modern.SDR_FILTER)
                actual["tone_map"] = "Hable SDR BT.709"
            filters += ["scale=960:960:force_original_aspect_ratio=decrease:force_divisible_by=2:reset_sar=1"]
            chain = ",".join(filters)
            if actual.get("tiles", 0) > 1:
                selection = ["-filter_complex", reference + chain + "[p]", "-map", "[p]"]
            else:
                selection = ["-map", f"0:{index}", "-vf", chain]
            self.run("ffmpeg", *INPUT, "-i", path, *selection, "-frames:v", "1", "-update", "1", preview)
            actual["preview_sha256"] = digest(preview)
            clock = "filter" if actual.get("tiles", 0) > 1 else "demux"
            mapping.extend(["-fps_mode", "passthrough", "-enc_time_base:v", clock, "-c:v", "rawvideo"])
        if audio:
            mapping += ["-map", "0:a", "-c:a", "pcm_s16le"]
        hashes = self.work / "decoded.sha256"
        start = time.monotonic()
        self.run("ffmpeg", *INPUT, "-i", path, *mapping, "-f", "framehash", hashes)
        actual["decode_seconds"] = round(time.monotonic() - start, 5)
        actual["decoded"], actual["decoded_sha256"] = read_hashes(hashes)
        actual["kind"] = "audio"
        if video:
            first = actual["decoded"][0]
            actual.update(width=first["width"], height=first["height"], frames=first["count"])
            actual["kind"] = "video" if audio or first["count"] > 1 else "image"
            if not audio and any(s["count"] > 1 for s in actual["decoded"][1:]):
                actual["kind"] = "sequence"
            if grids:
                dims = (grid["width"], grid["height"])
                if abs(actual.get("rotation", 0)) == 90:
                    dims = dims[::-1]
                if (actual["width"], actual["height"]) != dims:
                    raise ValueError(f"incomplete HEIF grid, expected {dims}")
            if main.get("nb_frames") and int(main["nb_frames"]) > first["count"] + 1:
                raise ValueError(f"decoded {first['count']} of {main['nb_frames']} declared frames")
        if audio:
            actual["audio_samples"] = next(x["count"] for x in actual["decoded"] if x["kind"] == "audio")
        if self.clips and actual["kind"] in ("video", "audio"):
            clip = preview.with_suffix(".mp4" if video else ".m4a")
            actual["clip_decoded_sha256"] = self.clip(path, clip, actual, index if video else None)
            actual["clip"] = "previews/" + clip.name
        return actual


def check_file(runner, path, name, number, dest, expected):
    row = dict(id=f"media.{number}", name=name, scope="media", status="failed")
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=".media-check-", dir=dest.parent) as tmp:
        runner.work = work = Path(tmp)
        try:
            row["sha256"] = digest(path)
            preview = f"previews/{number:06}.png"
            try:
                data = runner.inspect(path, dest / preview)
            except Rejected as exc:
                if expected == {"reject": True}:
                    row.update(status="passed", reason="按预期拒绝异常素材", actual={"reject": True})
                    return row
                raise
            row["actual"] = data
            data["source_sha256"] = row["sha256"]
            if (dest / preview).is_file():
                row["preview"] = preview
            if data.get("video_codec") and not data.get("audio_tracks") and (
                    path.suffix.lower() in {".jpg", ".jpeg", ".heic", ".heif", ".avif", ".hif"}
                    or data["container"] == "jpeg_pipe"
                    or data["tags"].get("major_brand") in ("heic", "heix", "mif1", "avif")):
                identifier = photos.identifier(path)
                if identifier:
                    data["live_id"] = identifier
                movie = work / "motion.mp4"
                if photos.motion(path, movie):
                    motion_preview = f"previews/{number:06}-motion.png"
                    runner.work = work / "motion"
                    runner.work.mkdir()
                    data["motion"] = runner.inspect(movie, dest / motion_preview)
                    data["kind"] = "motion"
                    if not data["motion"].get("frames"):
                        raise ValueError("motion component has no video")
                    row["motion_preview"] = motion_preview
            elif identifier := data["tags"].get(IDENTIFIER):
                data["live_id"] = identifier
            compare_fields(expected, data)
            row["status"] = "passed"
        except (OSError, ValueError, KeyError, IndexError, StopIteration, subprocess.TimeoutExpired) as exc:
            row["reason"] = str(exc) or type(exc).__name__
        finally:
            row["seconds"] = round(time.monotonic() - start, 4)
    return row


def paired(rows):
    groups = defaultdict(list)
    for row in rows:
        data = row.get("actual", {})
        if row["status"] == "passed" and isinstance(data.get("live_id"), str) and data["live_id"]:
            groups[data["live_id"].casefold()].append(row)
    for i, group in enumerate(groups.values()):
        types = {IDENTIFIER in r["actual"]["tags"] for r in group}
        rec = dict(id=f"pair.{i}", name=" + ".join(r["name"] for r in group), scope="pair")
        if len(types) == 2:
            yield dict(rec, status="passed", reason="静态照片 MakerNote 与 MOV 标识一致")
        else:
            yield dict(rec, status="uncovered", reason="缺少同标识的另一组件，未验证配对")


def media_changes(before, after, path=""):
    """Compare observed values, including track lists and embedded Motion Photo video."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            # Only these fields in a media record are local run artifacts. A tag
            # with the same name is still content and must be compared.
            if path in ("", "motion") and key in ("decode_seconds", "clip", "source_sha256"):
                continue
            field = f"{path}.{key}" if path else key
            if key not in before:
                yield dict(field=field, after=after[key])
            elif key not in after:
                yield dict(field=field, before=before[key])
            else:
                yield from media_changes(before[key], after[key], field)
    elif isinstance(before, list) and isinstance(after, list):
        for i in range(max(len(before), len(after))):
            field = f"{path}[{i}]"
            if i >= len(before):
                yield dict(field=field, after=after[i])
            elif i >= len(after):
                yield dict(field=field, before=before[i])
            else:
                yield from media_changes(before[i], after[i], field)
    elif before != after or type(before) is not type(after):
        yield dict(field=path, before=before, after=after)


def differences(rows, previous, slowdown):
    """Compare only the same bytes. Allow deliberate renames and flag missing inputs."""
    by_digest = defaultdict(dict)
    for row in rows:
        if row["scope"] == "media" and row.get("sha256"):
            by_digest[row["sha256"]][row["name"]] = row
    devices = {r["id"]: r for r in rows if r["scope"] == "hardware"}
    prior = {r["name"]: r.get("sha256") for r in previous["checks"] if r["scope"] == "media"}
    index = 0
    for old in previous["checks"]:
        if old["scope"] == "hardware" and old["status"] == "passed":
            key = old["id"]
            current = devices.get(key, {})
            state = current.get("status", "uncovered")
            reason = {"failed": "基线设备测试通过，本次失败", "skipped": "本次未完成设备测试",
                      "uncovered": "本次未包含相同接口或测试", "passed": "两次设备测试均通过"}
            note = reason[state]
            if current and (old.get("adapter") != current.get("adapter") or
                            old.get("device") and old["device"] != current.get("device")):
                note += "。设备或适配器选择不同，请核对实测环境"
                if state == "passed":
                    state = "manual"
            yield dict(id="compare." + key, name=key, scope="comparison", status=state, reason=note)
            continue
        if old["scope"] != "media":
            continue
        index += 1
        base = dict(id=f"compare.{index}", name=old["name"], scope="comparison")
        checksum = old.get("sha256")
        matches = by_digest.get(checksum, {})
        current = matches.pop(old["name"], None)
        if not current:
            # Reserve exact matches first when multiple files have the same bytes.
            renamed = next((name for name in matches if prior.get(name) != checksum), None)
            if renamed:
                current = matches.pop(renamed)
                base["name"] += " → " + current["name"]
        if not current:
            yield dict(base, status="uncovered", reason="原样片已变更或缺失")
            continue
        if old["status"] == "passed" and current["status"] == "failed":
            if current.get("actual"):
                base["changes"] = list(media_changes(old["actual"], current["actual"]))
            yield dict(base, status="failed", reason="基线可处理，当前版本失败")
            continue
        if old["status"] != "passed" or current["status"] != "passed":
            yield dict(base, status="skipped", reason="缺少两次成功的解码结果")
            continue
        before, after = old["actual"], current["actual"]
        changed = list(media_changes(before, after))
        reasons = []
        if changed:
            base["changes"] = changed
            fields = ", ".join(change["field"] for change in changed[:5])
            reasons.append(f"{len(changed)} 项输出差异（{fields}{'…' if len(changed) > 5 else ''}）")
        t1, t2 = before.get("decode_seconds"), after.get("decode_seconds")
        if t1 and t2:
            base["metrics"] = {"baseline": t1, "current": t2, "ratio": round(t2 / t1, 3)}
            if t2 > t1 * slowdown and t2 - t1 > 0.05:
                reasons.append(f"解码耗时增加 {(t2 / t1 - 1):.0%}")
        if reasons:
            yield dict(base, status="manual", reason="，".join(reasons))
        else:
            yield dict(base, status="passed", reason="未发现输出差异或明显减速")
    for matches in by_digest.values():
        for row in matches.values():
            if row["name"] in prior:
                continue
            index += 1
            yield dict(id=f"compare.{index}", name=row["name"], scope="comparison",
                       status="uncovered", reason="基线中无相同内容的样片")


def device_checks(ffmpeg, target, features, work, execute, adapter):
    try:
        return hardware.probe(ffmpeg, target, features, work, execute, adapter)
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        # A failed reference clip prevents every operation, but compiled capabilities
        # and missing required interfaces can still be reported independently.
        reason = str(exc) or type(exc).__name__
        if isinstance(exc, subprocess.TimeoutExpired) and exc.stderr:
            reason += "\n" + exc.stderr.decode(errors="replace")
        rows = hardware.probe(ffmpeg, target, features, work, execute=False)
        for row in rows:
            if row["compiled"]:
                row.update(status="failed", stage="seed", category="verification", reason=reason)
        return rows


def summarize(rows):
    scopes = defaultdict(list)
    for row in rows:
        scopes[row["scope"]].append(row)
    devices = hardware.summary(scopes.pop("hardware", []))
    counts = {scope: quality.counts(items) for scope, items in scopes.items()}
    return dict(counts=counts, hardware_summary=devices)


def run(args):
    media, out, folder = check_paths(args.media, args.out, args.bin)
    expected = json.loads(args.expect.read_bytes()) if args.expect else {}
    if not isinstance(expected, dict) or not all(isinstance(x, dict) for x in expected.values()):
        raise ValueError("Expected a JSON mapping of relative file names to field expectations")
    baseline = args.baseline
    if baseline and baseline.is_dir():
        baseline = baseline / "report.json"
    previous = json.loads(baseline.read_bytes()) if baseline else None
    if baseline and (not isinstance(previous, dict) or not previous.get("version")
                     or not isinstance(previous.get("checks"), list)):
        raise ValueError("Expected a local report.json as baseline")
    target = {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}[platform.system()]
    target += "-" + {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}[
        platform.machine().lower()]
    adapter = getattr(args, "d3d_adapter", None)
    if adapter is not None and (not args.hardware or not target.startswith("windows-") or not 0 <= adapter < 2**31):
        raise ValueError("--d3d-adapter requires Windows, --hardware and a nonnegative DXGI adapter index")
    runner = Runner(folder, args.timeout, args.clips)
    token = runner.versions()
    hashes = {k: digest(v) for k, v in runner.tools.items()}
    version = identify(folder, hashes, token, target)
    release = project_build(folder, version, target)
    if previous:
        validate_baseline(previous, release, target)
    if args.version and args.version not in (version, token):
        raise ValueError(f"Expected {args.version}, got {version}")
    features = verify.listings(runner.run)
    paths = list(scan(media))
    out.mkdir(parents=True, exist_ok=False)
    (out / "previews").mkdir()
    rows = []
    report = dict(version=version, upstream_token=token, target=target, host=platform.platform(), checks=rows,
                  binaries=hashes, options=dict(hardware=args.hardware, d3d_adapter=adapter,
                                                clips=args.clips, timeout=args.timeout))
    report["features"] = features
    if release:
        report["project_build"] = {k: release[k] for k in ("tag", "commit", "run_id", "repository")}
        report["project_build"]["complete"] = set(release["targets"]) == package.TARGETS
    if not paths:
        rows.append(dict(id="empty", scope="coverage", name="本地样片", status="uncovered",
                         reason="未找到可识别的媒体文件"))
    for i, path in enumerate(paths, 1):
        name = path.relative_to(media).as_posix()
        row = check_file(runner, path, name, i, out, expected.pop(name, {}))
        rows.append(row)
        data = row.get("actual", {})
        if row.get("preview") or data.get("audio_tracks"):
            note = "请人工核对方向、完整性、亮度和颜色" if row.get("preview") else ""
            if data.get("audio_tracks"):
                note += ("，" if note else "") + "请试听音轨并核对声道与同步"
            if "dolby" in data:
                note += "。杜比视界预览仅检查基础层，未验证动态元数据或增强层"
            if data.get("transfer") in ("smpte2084", "arib-std-b67") and not data.get("tone_map"):
                note += "。HDR 信息不完整或配置不适用，未作 SDR 映射"
            rows.append(dict(id=f"review.{i}", name=name, scope="review", status="manual", reason=note))
    rows.extend(paired(rows))
    for key, label, seen in [
        ("pair", "Apple 实况照片", any(r["scope"] == "pair" and r["status"] == "passed" for r in rows)),
        ("motion", "Android 动态照片", any("motion" in r.get("actual", {}) for r in rows)),
        ("dolby", "杜比视界基础层", any("dolby" in r.get("actual", {}) for r in rows)),
    ]:
        if not seen:
            rows.append(dict(id="coverage." + key, name=label, scope="coverage", status="uncovered",
                             reason="未识别到完整的对应样片"))
    for name in expected:
        rows.append(dict(id=f"missing.{len(rows)}", scope="media", name=name, status="failed",
                         reason="未找到预期样片"))
    with tempfile.TemporaryDirectory(prefix=".media-check-", dir=out.parent) as tmp:
        rows.extend(device_checks(runner.tools["ffmpeg"], target, features, Path(tmp), args.hardware, adapter))
    if previous:
        report["baseline"] = previous["version"]
        rows.extend(differences(rows, previous, args.slowdown))
    report.update(summarize(rows))
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "index.html").write_text(view.render(report), encoding="utf-8")
    print(json.dumps({**report["counts"], "hardware": report["hardware_summary"]["counts"]}))
    return 1 if any(row["status"] == "failed" for row in rows) or not paths else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True, help="directory containing ffmpeg and ffprobe")
    parser.add_argument("--media", type=Path, required=True, help="private local media directory")
    parser.add_argument("--out", type=Path, required=True, help="new, separate private output directory")
    parser.add_argument("--version", help="optional release tag or exact version token reported by both tools")
    parser.add_argument("--expect", type=Path, help="optional JSON subset of expected decoded metadata")
    parser.add_argument("--baseline", type=Path, help="local report.json or directory for a verified stable release")
    parser.add_argument("--timeout", type=int, default=300, help="timeout in seconds per media command")
    parser.add_argument("--slowdown", type=float, default=1.25, help="flag increases beyond this ratio")
    parser.add_argument("--hardware", action="store_true", help="run optional device tests on synthetic data")
    parser.add_argument("--d3d-adapter", type=int, help="DXGI index for D3D11/12 tests only (Windows --hardware)")
    parser.add_argument("--clips", action="store_true", help="also transcode up to three seconds for manual review")
    args = parser.parse_args()
    if args.slowdown <= 1 or args.timeout < 1:
        parser.error("slowdown must exceed 1 and timeout must be positive")
    try:
        return run(args)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
