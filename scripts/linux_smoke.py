"""Run the tested Linux CLI files in stock, driverless userlands on the native runner."""

import json
import re
import subprocess


# The native test job already covers Ubuntu 24.04. Check the oldest supported
# glibc and a separate distribution in clean containers sharing the host kernel.
IMAGES = {
    "linux.jammy": ("ubuntu:22.04", "ubuntu", "22.04", "2.35"),
    "linux.bookworm": ("debian:12-slim", "debian", "12", "2.36"),
}
CHECKS = {key: f"{image}: CPU H.264/AAC round trip without GPU drivers"
          for key, (image, *_) in IMAGES.items()}
MACHINES = {"x64": "x86_64", "arm64": "aarch64"}
FRAME = 96 * 64

# Send a short header and probe JSON, then the actual pixel and sample data.
# Only the two project executables are mounted, no host library directories.
SCRIPT = r"""
. /etc/os-release
test ! -e /dev/dri && test ! -e /dev/nvidiactl && test ! -e /dev/video0 || exit 1
printf '%s %s %s %s\n' "$ID" "$VERSION_ID" "$(uname -m)" "$(getconf GNU_LIBC_VERSION)"
/opt/bin/ffmpeg -nostdin -v error -xerror \
    -f lavfi -i testsrc2=size=96x64:rate=5:duration=1 \
    -f lavfi -i sine=frequency=440:sample_rate=48000:duration=1 \
    -c:v libx264 -preset ultrafast -c:a aac /tmp/clip.mp4
/opt/bin/ffprobe -v error -show_entries stream=codec_name,width,height -of json /tmp/clip.mp4
printf '\000'
/opt/bin/ffmpeg -nostdin -v error -xerror -hwaccel none -i /tmp/clip.mp4 \
    -map 0:v:0 -pix_fmt gray -f rawvideo /tmp/pixels \
    -map 0:a:0 -ac 1 -ar 48000 -f s16le /tmp/audio
wc -c < /tmp/pixels
cat /tmp/pixels /tmp/audio
"""


def validate(key, arch, metrics):
    """Check retained runtime evidence again when assembling and publishing."""
    image, distro, version, glibc = IMAGES[key]
    expected = {"image": image, "system": f"{distro} {version}", "glibc": glibc,
                "machine": MACHINES[arch], "video": "h264", "audio": "aac",
                "width": 96, "height": 64, "frames": 5}
    if (not isinstance(metrics, dict) or any(metrics.get(k) != v for k, v in expected.items())
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", str(metrics.get("image_id")))
            or type(metrics.get("samples")) is not int or not 48000 <= metrics["samples"] <= 49152):
        raise ValueError(f"{image}: invalid CPU compatibility evidence for {arch}")


def measure(key, arch, image_id, output):
    header, body = output.split(b"\n", 1)
    distro, version, machine, libc, glibc = header.decode().split()
    info, raw = body.split(b"\0", 1)
    size, data = raw.split(b"\n", 1)
    streams = {s["codec_name"]: s for s in json.loads(info)["streams"]}
    if libc != "glibc" or streams.keys() != {"h264", "aac"} or int(size) != 5 * FRAME:
        raise ValueError(f"{key}: unexpected runtime, media streams or picture dimensions")
    pictures, pcm = data[:5 * FRAME], data[5 * FRAME:]
    if len(pictures) != 5 * FRAME or len(pcm) % 2 or len(set(pcm)) < 16:
        raise ValueError(f"{key}: truncated video or invalid PCM")
    for offset in range(0, len(pictures), FRAME):
        frame = pictures[offset:offset + FRAME]
        if max(frame) - min(frame) <= 50:
            raise ValueError(f"{key}: blank video frame at {offset // FRAME}")
    result = {"image": IMAGES[key][0], "image_id": image_id, "system": f"{distro} {version}",
              "machine": machine, "glibc": glibc, "video": "h264", "audio": "aac",
              "width": streams["h264"]["width"], "height": streams["h264"]["height"],
              "frames": len(pictures) // FRAME, "samples": len(pcm) // 2}
    validate(key, arch, result)
    return result


def run(key, folder, arch):
    image = IMAGES[key][0]
    command = ["docker", "run", "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
               "--security-opt=no-new-privileges", "--user=65534:65534",
               "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=16m,mode=1777",
               "--env=NVIDIA_VISIBLE_DEVICES=void", "--volume", f"{folder.resolve()}:/opt/bin:ro",
               image, "/bin/sh", "-eu", "-c", SCRIPT]
    proc = subprocess.run(command, capture_output=True, timeout=240)
    if proc.returncode:
        error = proc.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"{image} exit {proc.returncode}: {error[-2000:]}")
    image_id = subprocess.check_output(
        ["docker", "image", "inspect", "--format={{.Id}}", image], text=True, timeout=30).strip()
    return measure(key, arch, image_id, proc.stdout)
