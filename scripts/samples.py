"""Stage pinned public test vectors and validate them on each native runner."""

import argparse
from array import array
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

if __package__:
    from . import upstream
else:
    import upstream


CATALOG = Path(__file__).resolve().parents[1] / "config" / "samples.json"
CHECKS = {
    "public.files": "public media sources, licenses, sizes and SHA-256",
    "public.images": "JPEG photo, alpha PNG and WebP, AVIF and generic HEIF",
    "public.grid": "HEIC 48-tile reconstruction and 4032x3024 edge crop",
    "public.orient": "HEIC display matrices and upright mirrored/rotated pixels",
    "public.burst": "HEIC four-image burst, third image primary",
    "public.meta": "HEIC capture time, GPS coordinates and altitude",
    "public.pq": "10-bit BT.2020 PQ still, mastering and content light metadata",
    "public.sequence": "HEIF cover and 24-frame HEVC sequence",
    "public.invalid": "truncated HEIC rejection and mislabeled JPEG recovery",
    "public.video": "60 fps H.264/AAC and VP9/Opus, every frame and both soundtracks",
    "public.audio": "MP3 stereo separation, Ogg FLAC and Vorbis with cover art",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def catalog():
    data = json.loads(CATALOG.read_bytes())
    records = data["samples"]
    names = set()
    require({s["check"] for s in records} == CHECKS.keys() - {"public.files"}, "Missing sample category")
    for item in records:
        source = data["sources"][item["source"]]
        name = item["file"]
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]+", name) and name.lower() not in names,
                f"Unsafe or duplicate sample name: {name}")
        names.add(name.lower())
        require(source["license"] in ("CC0-1.0", "Public domain") and source["credit"]
                and source["origin"].startswith("https://") and item["url"].startswith("https://"),
                f"{name}: missing license or provenance")
        require(0 < item["bytes"] <= 8 * 1024 * 1024 and re.fullmatch("[a-f0-9]{64}", item["sha256"]),
                f"{name}: invalid size or hash")
        require(item.get("reject") or item.get("video") or item.get("audio"), f"{name}: no expectations")
        if "video" in item:
            require(len(item["frames"]) == len(item["pixels"]) > 0
                    and all(re.fullmatch("[a-f0-9]{64}", d) for d in item["pixels"]),
                    f"{name}: incomplete video reference")
    return records


def verify_file(path, item):
    require(not path.is_symlink() and path.is_file() and path.stat().st_size == item["bytes"],
            f"Missing or wrong size: {path}")
    require(hashlib.sha256(path.read_bytes()).hexdigest() == item["sha256"], f"SHA-256 mismatch: {path}")


def fetch(out):
    records = catalog()
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out) as work:
        for item in records:
            path = out / item["file"]
            if not path.exists():
                temp = Path(work) / path.name
                upstream.download(item["url"], temp, item["bytes"])
                verify_file(temp, item)
                temp.replace(path)
            verify_file(path, item)
            print(f"{path.name}  {item['sha256']}", flush=True)


def frames(suite, path, item, index, automatic=False):
    # Keep the decoder's native pixel planes. JPEG uses the reference integer
    # IDCT to avoid architecture-dependent rounding. No scaling or screenshots.
    options = ["-idct", "int"] if item["video"] == "mjpeg" else []
    mapping = [] if automatic else ["-map", f"0:v:{index}"]
    raw = suite.ff(*options, "-i", str(path), *mapping, "-an", "-c:v", "rawvideo", "-threads:v", "1",
                   "-pix_fmt", "+", "-fps_mode", "passthrough", "-f", "framehash", "-")
    lines = raw.decode("ascii").splitlines()
    require(f"#dimensions 0: {item['display']}" in lines, f"{path.name}: wrong displayed dimensions")
    hashes = [row.split(",")[5].strip() for row in lines if row and not row.startswith("#")]
    require(len(hashes) == item["frames"][index], f"{path.name}: unexpected frame count {len(hashes)}")
    # For a sequence, hash the ordered concatenation of lowercase hexadecimal digests.
    actual = hashes[0] if len(hashes) == 1 else hashlib.sha256("".join(hashes).encode()).hexdigest()
    require(actual == item["pixels"][index], f"{path.name}: picture mismatch on stream {index}: {actual}")


def tones(pcm, item):
    rate, seconds, hz = item["rate"], item["seconds"], item["hz"]
    # All six targets are little-endian. Preserve every channel at native rate.
    values = array("h", pcm)
    require(len(values) == rate * seconds * len(hz), f"{item['file']}: unexpected PCM length")
    for channel, expected in enumerate(hz):
        signal = values[channel::len(hz)]
        for second in range(seconds):
            block = signal[second * rate:(second + 1) * rate]
            rms = math.sqrt(sum(v * v for v in block) / rate)
            pitch = sum(a <= 0 < b for a, b in zip(block, block[1:]))
            require(1700 <= rms <= 3300 and abs(pitch - expected) <= 2,
                    f"{item['file']}: channel {channel} at {second}s, {pitch} Hz, RMS {rms:.1f}")


def coordinates(tags):
    def number(s):
        return Fraction(s.strip().replace(":", "/"))

    def degrees(key, directions):
        d, m, s = map(number, tags["GPSInfo/GPS" + key].split(","))
        sign = directions[tags["GPSInfo/GPS" + key + "Ref"]]
        return float(sign * (d + m / 60 + s / 3600))

    return (degrees("Latitude", {"N": 1, "S": -1}), degrees("Longitude", {"E": 1, "W": -1}),
            float(number(tags["GPSInfo/GPSAltitude"])) * (-1 if int(tags["GPSInfo/GPSAltitudeRef"]) else 1))


def verify_sample(suite, path, item):
    name = path.name
    if "reject" in item:
        try:
            suite.ff("-i", str(path), "-f", "null", "-")
        except ValueError as error:
            require(re.search("corrupt input packet|invalid data found|partial file|unexpected end of file",
                              str(error), re.I), f"{name}: unrelated failure: {error}")
            return
        raise ValueError(f"{name}: accepted truncated data")

    extra = ["-show_stream_groups"] if "tiles" in item else []
    info = json.loads(suite.run("ffprobe", "-show_streams", *extra, "-of", "json", str(path)))
    videos = [s for s in info["streams"] if s["codec_type"] == "video"]
    audios = [s for s in info["streams"] if s["codec_type"] == "audio"]
    if "audio" in item:
        require(len(audios) == 1 and audios[0]["codec_name"] == item["audio"]
                and int(audios[0]["sample_rate"]) == item["rate"] and audios[0]["channels"] == len(item["hz"]),
                f"{name}: wrong audio stream")
        tones(suite.ff("-i", str(path), "-vn", "-f", "s16le", "-"), item)
        if item.get("cover"):
            tags = {k.lower(): v for k, v in audios[0]["tags"].items()}
            require(tags.get("title") == item["title"] and videos[0]["disposition"]["attached_pic"],
                    f"{name}: missing title or cover")
    if "video" not in item:
        return
    require(videos and all(v["codec_name"] == item["video"] for v in videos), f"{name}: wrong video codec")
    first = videos[0]
    if "tiles" in item:
        grid = info["stream_groups"][0]["components"][0]
        cols, rows = item["tiles"]
        size = item["tile_size"]
        layout = [(tile["stream_index"], tile["tile_horizontal_offset"], tile["tile_vertical_offset"])
                  for tile in grid["subcomponents"]]
        require(grid["nb_tiles"] == len(videos) == cols * rows
                and layout == [(i, i % cols * size, i // cols * size) for i in range(cols * rows)]
                and all(v["width"] == v["height"] == size for v in videos)
                and f"{grid['width']}x{grid['height']}" == item["display"], f"{name}: invalid grid")
    else:
        require(len(videos) == len(item["frames"]), f"{name}: unexpected stream count")
    if "fps" in item:
        require(Fraction(videos[-1]["avg_frame_rate"]) == item["fps"], f"{name}: wrong frame rate")
    if "primary" in item:
        require([i for i, s in enumerate(videos) if s["disposition"]["default"]] == [item["primary"]],
                f"{name}: wrong primary item")
        frames(suite, path, item, item["primary"], automatic=True)
    if "date" in item:
        decoded = json.loads(suite.run("ffprobe", "-show_frames", "-of", "json", str(path)))
        tags = decoded["frames"][0]["tags"]
        require(tags["ExifIFD/DateTimeOriginal"] == item["date"]
                and all(abs(a - b) < 1e-6 for a, b in zip(coordinates(tags), item["gps"], strict=True)),
                f"{name}: wrong capture date or GPS")
    side = {row["side_data_type"]: row for row in first.get("side_data_list", [])}
    if "matrix" in item:
        matrix = side["Display Matrix"]["displaymatrix"].strip().splitlines()
        values = [int(v) for line in matrix[:2] for v in line.split()[1:3]]
        require(values == [x * 65536 for x in item["matrix"]]
                and f"{first['width']}x{first['height']}" == item["coded"], f"{name}: wrong orientation")
    if "transfer" in item:
        light = side["Content light level metadata"]
        require(first["pix_fmt"] == item["pix_fmt"] and first["color_transfer"] == item["transfer"]
                and first["color_primaries"] == item["primaries"] and first["color_space"] == item["space"]
                and light["max_content"] == item["max_cll"] and light["max_average"] == item["max_fall"]
                and Fraction(side["Mastering display metadata"]["max_luminance"]) == 1000,
                f"{name}: wrong PQ color or mastering data")
    for i in range(len(item["frames"])):
        frames(suite, path, item, i, automatic=len(item["frames"]) == 1)


def media(suite, samples_dir: Path):
    with suite.check("public.files"):
        records = catalog()
        folder = samples_dir.resolve()
        for item in records:
            verify_file(folder / item["file"], item)
    for check in CHECKS:
        if check != "public.files":
            with suite.check(check):
                for item in records:
                    if item["check"] == check:
                        verify_sample(suite, folder / item["file"], item)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["fetch"])
    parser.add_argument("--out", type=Path, required=True)
    fetch(parser.parse_args().out)
