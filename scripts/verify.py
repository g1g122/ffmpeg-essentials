"""Run mandatory synthetic, licensed media and optional hardware tests on the target OS."""

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import struct
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from . import elf, hardware, linux_smoke, modern, photos, quality, samples
else:
    import elf
    import hardware
    import linux_smoke
    import modern
    import photos
    import quality
    import samples

MAX_BYTES = 150 * 1024 * 1024
CHECKS = {
    "abi": "native binaries and imports",
    "version": "versions and build configuration",
    "features": "required codecs, formats, filters and acceleration",
    "mp4": "MP4 H.264 AAC and metadata",
    "pair": "MOV HEVC AAC and Live Photo JPEG companion",
    "heic": "single-item HEIC / HEIF decode",
    "images": "PNG thumbnail, WebP, AVIF",
    "transcode": "WebM VP9 Opus to Matroska AV1 FLAC",
    "mp3": "FLAC to mp3",
    "vorbis": "FLAC to vorbis",
    **modern.CHECKS, **photos.CHECKS, **samples.CHECKS,
}
REQUIRED = {
    "encoders": "mjpeg png libwebp libx264 libx265 libaom-av1 libvpx-vp9 "
                "aac libmp3lame flac libopus libvorbis",
    "decoders": "mjpeg png webp h264 hevc libdav1d vp9 aac mp3 flac opus vorbis libopus libvorbis",
    "muxers": "image2 webp avif mp4 mov matroska webm mp3 flac opus ogg",
    "demuxers": "image2 mov mp4 matroska webm mp3 flac ogg lavfi",
    "filters": "thumbnail scale zscale crop transpose rotate overlay fps drawtext "
               "subtitles ass aresample volume testsrc2 sine xstack hflip vflip "
               "sidedata tonemap colorspace setpts setsar format",
    "protocols": "file pipe",
}
BUILD_FLAGS = (
    "--disable-autodetect --enable-runtime-cpudetect "
    "--enable-gpl --enable-version3 --enable-static --disable-shared --disable-ffplay "
    "--enable-zlib --enable-libass --enable-libfribidi --enable-libharfbuzz "
    "--enable-libfreetype --enable-libvorbis --enable-libmp3lame --enable-libopus "
    "--enable-libvpx --enable-libwebp --enable-libx264 --enable-libx265 "
    "--enable-libaom --enable-libdav1d --enable-libzimg"
)
# Direct imports may only target inbox Windows DLLs and API sets.
WINDOWS_DLLS = set("""
    advapi32 avicap32 avrt bcrypt cabinet cfgmgr32 comdlg32 comctl32 crypt32
    d3d11 d3d12 d3d9 dbghelp dnsapi dwmapi dxgi dxva2 gdi32 imm32 iphlpapi
    kernel32 ksuser mf mfplat mfreadwrite msimg32 msvcrt ncrypt normaliz ntdll
    ole32 oleaut32 opengl32 powrprof propsys psapi rpcrt4 secur32 setupapi
    shell32 shlwapi strmiids ucrtbase user32 userenv uuid version winhttp
    wininet winmm wldap32 ws2_32 wtsapi32
""".split())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def checks_for(target):
    return {**CHECKS, **linux_smoke.CHECKS} if target.startswith("linux-") else CHECKS


def pe_imports(data, arch):
    """Read ordinary and delayed PE32+ DLL imports without needing an SDK."""
    def read(fmt, offset):
        return struct.unpack_from("<" + fmt, data, offset)

    pe, = read("I", 60)
    signature, machine, count, header_size = read("4sHH12xH", pe)
    opt = pe + 24
    require(signature == b"PE\0\0" and read("H", opt) == (0x20B,), "not PE32+")
    require(machine == {"x64": 0x8664, "arm64": 0xAA64}[arch], "wrong PE architecture")
    sections = [read("III", opt + header_size + i * 40 + 12) for i in range(count)]

    def offset(rva):
        for base, size, ptr in sections:
            if base <= rva < base + size:
                return ptr + rva - base
        raise ValueError("invalid PE section reference")

    dlls = set()
    for directory, stride, name in [(1, 20, 12), (13, 32, 4)]:
        rva, size = read("II", opt + 112 + directory * 8)
        if not rva:
            continue
        for entry in range(0, size, stride):
            address, = read("I", offset(rva) + entry + name)
            if not address:
                break
            pos = offset(address)
            dlls.add(data[pos:data.index(b"\0", pos)].decode("ascii").lower())
    require(dlls, "empty PE import table")
    return sorted(dlls)


def check_dlls(dlls):
    for dll in dlls:
        require(dll.endswith(".dll") and (dll[:-4] in WINDOWS_DLLS or
                re.fullmatch(r"(?:api|ext)-ms-win-[\w-]+\.dll", dll)),
                f"unexpected DLL: {dll}")


def dependencies(path, system, arch):
    if system == "windows":
        imports = pe_imports(path.read_bytes(), arch)
        check_dlls(imports)
        return imports
    require(system == "macos", f"unexpected non-ELF platform: {system}")
    cpu = subprocess.check_output(["lipo", "-archs", path], text=True).strip()
    require(cpu == {"x64": "x86_64", "arm64": "arm64"}[arch], "wrong Mach-O architecture")
    commands = subprocess.check_output(["otool", "-l", path], text=True)
    minimum = re.search(r"^\s*minos\s+(\d+(?:\.\d+){0,2})\s*$", commands, re.MULTILINE)
    require(minimum, "missing Mach-O deployment target")
    require(tuple(map(int, minimum[1].split("."))) <= (13, 0, 0),
            f"requires macOS {minimum[1]}, exceeds 13.0")
    lines = subprocess.check_output(["otool", "-L", path], text=True).splitlines()
    libraries = [line.strip().split(" (")[0] for line in lines[1:]]
    require(libraries, "empty Mach-O import list")
    for lib in libraries:
        require(lib.startswith(("/System/Library/", "/usr/lib/")) and ".." not in Path(lib).parts,
                f"unexpected dylib: {lib}")
    return libraries


def features_from_listing(text):
    """Accept both old and new FFmpeg flag columns and split format aliases."""
    result = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) > 2 and fields[:2] == ["D", "d"]:
            fields = fields[1:]  # FFmpeg 9 marks input devices with a separate "d".
        if len(fields) >= 2 and re.fullmatch(r"[A-Z.d|]+", fields[0]) and fields[1] != "=":
            result.update(fields[1].split(","))
        elif len(fields) == 1 and re.fullmatch(r"[a-z0-9_]+", fields[0]):
            result.add(fields[0])  # protocols and hwaccels
    return sorted(result)


CPU_FEATURES = {
    "x64": ("SSE", "SSE2", "AVX", "AVX2", "AVX512"),
    "arm64": ("NEON", "SVE"),
}


def check_cpu_options(options, arch):
    """Only inspect global compiler options, never the flags of dispatched objects."""
    baseline = ("x86-64", "x86_64") if arch == "x64" else ("aarch64", "armv8-a", "armv8-a+simd")
    for word in options.split():
        flag = word.strip("'\"").lower()
        key, _, value = flag.partition("=")
        if ((key in ("--cpu", "-march", "-mcpu") and value not in (*baseline, "generic"))
                or flag.startswith(("-mavx", "-msve", "-mssse3", "-msse3", "-msse4", "/arch:avx"))
                or flag in ("-mtune=native", "-mfma", "-mfma4", "-mf16c", "-mbmi", "-mbmi2",
                            "-mpopcnt", "-maes", "-msha")):
            raise ValueError(f"invalid configuration: non-portable CPU option {word}")


def check_cpu_build(reports, target):
    """Check what configure actually detected, including flags inherited from the environment."""
    arch = target.split("-")[1]
    header = (reports / "config.h").read_text(encoding="utf-8")
    enabled = set(re.findall(r"^#define\s+(\w+)\s+1\s*$", header, re.MULTILINE))
    required = {"CONFIG_RUNTIME_CPUDETECT", *("HAVE_" + name for name in CPU_FEATURES[arch])}
    required.update(("ARCH_X86_64", "HAVE_X86ASM") if arch == "x64" else ("ARCH_AARCH64",))
    if missing := sorted(required - enabled):
        raise ValueError(f"{target}: missing CPU capabilities in config.h: {missing}")
    make = (reports / "config.mak").read_text(encoding="utf-8")
    assignments = re.findall(r"^(CC|CXX|AS|OBJCC|CFLAGS|CXXFLAGS|OBJCFLAGS|CPPFLAGS|ASFLAGS)"
                             r"\s*[:+?]?=(.*)$", make, re.MULTILINE)
    require(any(key == "CFLAGS" for key, _ in assignments), "missing CFLAGS in config.mak")
    for _, options in assignments:
        check_cpu_options(options, arch)
    return {"runtime_cpudetect": True, "compiled": list(CPU_FEATURES[arch])}


def check_flags(flags, target):
    expected = set(BUILD_FLAGS.split())
    if target == "windows-x64":
        expected.update(hardware.WINDOWS_X64_FLAGS)
    elif target.startswith("linux-"):
        expected.update(hardware.LINUX_FLAGS)
        if target == "linux-x64":
            expected.update(hardware.LINUX_X64_FLAGS)
    if missing := sorted(expected.difference(flags)):
        raise ValueError(f"missing configuration flags: {missing}")
    banned = {"--enable-nonfree", "--enable-shared", "--enable-ffplay", "--enable-cuda-nvcc",
              "--enable-cuda-sdk", "--enable-libnpp", "--enable-libfdk-aac", "--disable-asm",
              "--disable-runtime-cpudetect"}
    arch = target.split("-")[1]
    if arch == "x64":
        banned.add("--disable-x86asm")
    banned.update("--disable-" + name.lower() for name in CPU_FEATURES[arch])
    for flag in flags:
        key, _, value = flag.partition("=")
        if key in banned or (flag.startswith("--nvcc=") and not re.fullmatch(
                r"--nvcc=(?:[\w./-]+/)?clang(?:-\d+)?", flag)):
            raise ValueError(f"invalid configuration: {flag}")
        if key.startswith("--extra-") or key in ("--cc", "--cxx", "--objcc", "--as"):
            check_cpu_options(value, arch)
        elif key == "--cpu" or not flag.startswith("--"):
            check_cpu_options(flag, arch)
    restricted = set(hardware.WINDOWS_X64_FLAGS) | set(hardware.LINUX_FLAGS)
    if extras := restricted.intersection(flags) - expected:
        raise ValueError(f"unexpected vendor configuration for {target}: {sorted(extras)}")
    if "--enable-cuda-llvm" in expected:
        require(sum(flag.startswith("--nvcc=") for flag in flags) == 1, "CUDA-LLVM compiler not recorded")
    else:
        require(not any(flag.startswith("--nvcc=") for flag in flags), "unexpected CUDA compiler")


def check_contract(features, target):
    system = target.split("-")[0]
    required = dict(REQUIRED)
    if system == "windows":
        required["hwaccels"] = "d3d11va dxva2 d3d12va"
        required["encoders"] += " h264_mf hevc_mf"
        required["filters"] += " scale_d3d11 scale_d3d12 hwupload hwdownload"
        if target == "windows-x64":
            required["encoders"] += " h264_amf hevc_amf"
            required["decoders"] += " h264_amf"
            required["filters"] += " vpp_amf"
    elif system == "macos":
        required["hwaccels"] = "videotoolbox"
        required["encoders"] += " h264_videotoolbox hevc_videotoolbox aac_at"
        required["decoders"] += " aac_at"
        required["filters"] += " scale_vt hwdownload"
    elif system == "linux":
        required["hwaccels"] = "vaapi"
        required["encoders"] += " h264_v4l2m2m h264_vaapi hevc_vaapi"
        required["decoders"] += " h264_v4l2m2m"
        required["filters"] += " scale_vaapi hwupload hwdownload"
    if target == "windows-x64" or system == "linux":
        required["hwaccels"] += " cuda"
        required["encoders"] += " h264_nvenc hevc_nvenc"
        required["decoders"] += " h264_cuvid hevc_cuvid"
        required["filters"] += " scale_cuda thumbnail_cuda overlay_cuda"
    if target in ("windows-x64", "linux-x64"):
        required["hwaccels"] += " qsv"
        required["encoders"] += " h264_qsv hevc_qsv"
        required["decoders"] += " h264_qsv hevc_qsv"
        required["filters"] += " scale_qsv vpp_qsv"
    for key, values in required.items():
        missing = sorted(set(values.split()).difference(features[key]))
        require(not missing, f"missing {key}: {missing}")
    for key in ("encoders", "decoders", "filters"):
        forbidden = [name for name in features[key] if name == "libfdk_aac" or name.endswith("_npp")]
        require(not forbidden, f"nonfree {key}: {forbidden}")
    check_flags(shlex.split(features["configuration"]), target)
    for spec in hardware.operations(target):
        require(hardware.compiled(features, *spec), f"missing device interface: {spec}")


def listings(run):
    values = {k: features_from_listing(run("ffmpeg", "-" + k).decode()) for k in (*REQUIRED, "hwaccels")}
    text = run("ffmpeg", "-h", "decoder=h264").decode()
    devices = re.search(r"Supported hardware devices: *([^\r\n]*)", text)
    values["h264_devices"] = sorted(set(devices[1].split())) if devices else []
    return values


def heic_from_mp4(mp4):
    """Wrap one generated HEVC access unit in a single-item HEIF container."""
    pack = struct.pack

    def box(kind, body):
        return pack(">I4s", 8 + len(body), kind) + body

    def extract(kind):
        pos = mp4.index(kind) - 4
        length, = struct.unpack_from(">I", mp4, pos)
        require(8 < length <= len(mp4) - pos, f"invalid {kind!r} box")
        return mp4[pos + 8:pos + length]

    data = extract(b"mdat")
    flags = bytes(4)
    ftyp = box(b"ftyp", b"heic" + flags + b"mif1heic")
    hdlr = box(b"hdlr", bytes(8) + b"pict" + bytes(13))
    pitm = box(b"pitm", flags + pack(">H", 1))
    infe = box(b"infe", pack(">IHH", 2 << 24, 1, 0) + b"hvc1\0")
    iinf = box(b"iinf", flags + pack(">H", 1) + infe)
    ispe = box(b"ispe", flags + pack(">II", 96, 64))
    ipco = box(b"ipco", ispe + box(b"hvcC", extract(b"hvcC")))
    ipma = box(b"ipma", flags + pack(">IHBBB", 1, 1, 2, 1, 0x82))
    iprp = box(b"iprp", ipco + ipma)

    def meta(offset):
        iloc = box(b"iloc", flags + pack(">HHHHHII", 0x4400, 1, 1, 0, 1, offset, len(data)))
        return box(b"meta", flags + hdlr + pitm + iloc + iinf + iprp)

    return ftyp + meta(len(ftyp) + len(meta(0)) + 8) + box(b"mdat", data)


def paired_jpeg(jpeg, identifier):
    """Insert an EXIF Apple MakerNote with ContentIdentifier (ASCII tag 0x0011)."""
    def ifd(tag, kind, count, offset):
        return struct.pack(">HHHIII", 1, tag, kind, count, offset, 0)

    value = identifier.encode("ascii") + b"\0"
    maker = b"Apple iOS\0\0\x01MM" + ifd(17, 2, len(value), 14 + 18) + value
    # Also mirror the ID in ImageDescription for tools that cannot interpret Apple tags.
    exif = b"Exif\0\0MM\0*\0\0\0\x08"
    exif += struct.pack(">HHHIIHHIII", 2, 0x010E, 2, len(value), 56 + len(maker),
                        0x8769, 4, 1, 38, 0)
    exif += ifd(0x927C, 7, len(maker), 56) + maker + value
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif + jpeg[2:]


def report_totals(checks, optional):
    devices = [r for r in optional if r["scope"] == "hardware"]
    coverage = [r for r in optional if r["scope"] == "coverage"]
    return dict(counts=dict(core=quality.counts(checks), coverage=quality.counts(coverage)),
                hardware_summary=hardware.summary(devices))


class Suite:
    def __init__(self, folder, target, version, output):
        self.system, self.arch = target.split("-")
        self.checks = checks_for(target)
        self.version = version
        self.tools = {name: folder.resolve() / (name + (".exe" if self.system == "windows" else ""))
                      for name in ("ffmpeg", "ffprobe")}
        self.out = output
        self.features = {"target": target, "version": version, "binaries": {}}
        self.report = {"target": target, "version": version, "status": "failed",
                       "host": platform.platform(), "checks": []}

    @contextmanager
    def check(self, name):
        scope = "public" if name in samples.CHECKS else "synthetic"
        if name in ("abi", "version", "features") or name in linux_smoke.CHECKS:
            scope = "build"
        entry = {"id": name, "name": self.checks[name], "scope": scope, "status": "failed"}
        self.report["checks"].append(entry)
        start = time.monotonic()
        try:
            yield entry
            entry["status"] = "passed"
        except Exception as error:
            entry["reason"] = str(error)
            entry["error"] = str(error)
            raise
        finally:
            entry["seconds"] = round(time.monotonic() - start, 3)
            print(json.dumps(entry), flush=True)

    def run(self, tool, *args):
        command = [str(self.tools[tool]), "-hide_banner", "-v", "error", *args]
        with (self.out / "verify.log").open("a", encoding="utf-8") as log:
            print(shlex.join(command), file=log, flush=True)
            proc = subprocess.run(command, cwd=self.work, capture_output=True, timeout=120,
                                  stdin=subprocess.DEVNULL)
            stderr = proc.stderr.decode("utf-8", "replace").strip()
            if stderr:
                print(stderr, file=log)
            require(proc.returncode == 0, f"{tool} exited {proc.returncode}: {stderr[-2000:]}")
            return proc.stdout

    def inspect(self):
        with self.check("abi"):
            host = {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}[platform.system()]
            machine = platform.machine().lower()
            require(self.system == host and machine in {"x64": ("amd64", "x86_64"),
                    "arm64": ("arm64", "aarch64")}[self.arch], f"wrong runner: {host} {machine}")
            for name, path in self.tools.items():
                size = path.stat().st_size
                require(0 < size <= MAX_BYTES, f"{path.name} size out of range: {size}")
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                binary = {"bytes": size, "sha256": digest}
                if self.system == "linux":
                    binary["elf"] = elf.inspect(path, self.arch)
                    binary["dependencies"] = binary["elf"]["needed"]
                else:
                    binary["dependencies"] = dependencies(path, self.system, self.arch)
                self.features["binaries"][name] = binary

        with self.check("version"):
            for name in self.tools:
                version = self.run(name, "-version").decode()
                require(re.match(rf"{name} version n?{re.escape(self.version)}(?:\s|-)", version),
                        f"expected {self.version}, got {version[:80]!r}")
                config = next((line.removeprefix("configuration: ") for line in version.splitlines()
                               if line.startswith("configuration: ")), None)
                require(config, f"missing {name} configuration")
                require(self.features.setdefault("configuration", config) == config,
                        "ffmpeg and ffprobe configurations differ")

        with self.check("features"):
            self.features.update(listings(self.run))
            check_contract(self.features, self.features["target"])
            # Native CI receives the compiler reports. Standalone binary retests may lack them.
            if any((self.out / name).exists() for name in ("build.json", "config.h", "config.mak")):
                self.features["cpu"] = check_cpu_build(self.out, self.features["target"])

    def ff(self, *args):
        return self.run("ffmpeg", "-nostdin", "-xerror", "-abort_on", "empty_output", *args)

    def probe(self, path, video=None, audio=None, size=(96, 64)):
        info = json.loads(self.run("ffprobe", "-show_streams", "-show_format", "-of", "json", path))
        streams = {stream["codec_type"]: stream for stream in info["streams"]}
        if video:
            stream = streams["video"]
            require((stream["codec_name"], stream["width"], stream["height"]) == (video, *size),
                    f"{path}: unexpected video stream {stream}")
            pixels = self.ff("-i", path, "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-")
            require(len(pixels) == size[0] * size[1] and max(pixels) - min(pixels) > 50,
                    f"{path}: invalid decoded picture")
        if audio:
            require(streams["audio"]["codec_name"] == audio, f"{path}: expected {audio}")
            # The default FFmpeg decoder alone cannot exercise the linked Xiph library.
            decoders = (audio, "lib" + audio) if audio in ("opus", "vorbis") else (None,)
            for decoder in decoders:
                options = ("-c:a", decoder) if decoder else ()
                samples = self.ff(*options, "-i", path, "-ac", "1", "-ar", "48000", "-f", "s16le", "-")
                require(len(samples) >= 80000 and len(set(samples)) > 8,
                        f"{path}: invalid audio from {decoder or audio}")
        return info["format"].get("tags", {})

    def media(self):
        picture = ["-f", "lavfi", "-i", "testsrc2=size=96x64:rate=5:duration=1"]
        tone = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1"]
        fast_hevc = ["-c:v", "libx265", "-preset", "ultrafast",
                     "-x265-params", "pools=none:frame-threads=1:log-level=error"]
        with self.check("mp4"):
            self.ff(*picture, *tone, "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-metadata", "title=Essentials", "source.mp4")
            tags = self.probe("source.mp4", "h264", "aac")
            require(tags.get("title") == "Essentials", "missing MP4 title")

        with self.check("pair"):
            identifier = "1B1E4D51-6227-4C63-82AE-FEA02AF4A40B"
            key = "com.apple.quicktime.content.identifier"
            self.ff("-i", "source.mp4", *fast_hevc, "-tag:v", "hvc1", "-c:a", "copy",
                    "-movflags", "use_metadata_tags", "-metadata", f"{key}={identifier}", "pair.mov")
            self.ff("-i", "pair.mov", "-frames:v", "1", "-c:v", "mjpeg", "still.jpg")
            jpeg = paired_jpeg((self.work / "still.jpg").read_bytes(), identifier)
            (self.work / "pair.jpg").write_bytes(jpeg)
            tags = self.probe("pair.mov", "hevc", "aac")
            frames = json.loads(self.run("ffprobe", "-show_frames", "-of", "json", "pair.jpg"))
            require(tags.get(key) == identifier and identifier in frames["frames"][0]["tags"].values(),
                    "missing Live Photo content identifier")
            self.probe("pair.jpg", "mjpeg")

        with self.check("heic"):
            self.ff(*picture, "-frames:v", "1", *fast_hevc, "-tag:v", "hvc1", "one.mp4")
            (self.work / "one.heic").write_bytes(heic_from_mp4((self.work / "one.mp4").read_bytes()))
            self.probe("one.heic", "hevc")

        with self.check("images"):
            self.ff("-i", "pair.mov", "-vf", "thumbnail=5,scale=48:32,transpose=1",
                    "-frames:v", "1", "thumb.png")
            self.probe("thumb.png", "png", size=(32, 48))
            self.ff("-i", "thumb.png", "-c:v", "libwebp", "thumb.webp")
            self.probe("thumb.webp", "webp", size=(32, 48))
            self.ff("-i", "thumb.webp", "-c:v", "libaom-av1", "-cpu-used", "8",
                    "-still-picture", "1", "thumb.avif")
            self.probe("thumb.avif", "av1", size=(32, 48))

        with self.check("transcode"):
            self.ff("-i", "source.mp4", "-c:v", "libvpx-vp9", "-deadline", "realtime",
                    "-cpu-used", "8", "-c:a", "libopus", "clip.webm")
            self.probe("clip.webm", "vp9", "opus")
            self.ff("-i", "clip.webm", "-c:v", "libaom-av1", "-cpu-used", "8",
                    "-c:a", "flac", "clip.mkv")
            self.probe("clip.mkv", "av1", "flac")
            self.ff("-c:v", "libdav1d", "-i", "clip.mkv", "-f", "null", "-")

        for encoder, codec, filename in (("libmp3lame", "mp3", "clip.mp3"),
                                         ("libvorbis", "vorbis", "clip.ogg")):
            with self.check(codec):
                self.ff("-i", "clip.mkv", "-vn", "-af", "volume=0.5", "-c:a", encoder, filename)
                self.probe(filename, audio=codec)

    def verify(self, samples_dir=None, devices=False):
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "verify.log").write_text("", encoding="utf-8")
        try:
            with tempfile.TemporaryDirectory() as work:
                self.work = Path(work)
                self.inspect()
                self.media()
                modern.media(self)
                photos.media(self)
                if not samples_dir:
                    raise ValueError("required public media not staged, use --samples")
                samples.media(self, samples_dir.resolve())
                if self.system == "linux":
                    for key in linux_smoke.CHECKS:
                        with self.check(key) as entry:
                            entry["metrics"] = linux_smoke.run(key, self.tools["ffmpeg"].parent, self.arch)
                require({c["id"] for c in self.report["checks"]} == self.checks.keys(), "missing core checks")
                self.report["optional"] = hardware.probe(
                    self.tools["ffmpeg"], self.features["target"], self.features, self.work, devices
                ) + quality.limitations()
            self.report["status"] = "passed"
        except Exception as exc:
            self.report["error"] = str(exc)
            raise
        finally:
            done = {c["id"] for c in self.report["checks"]}
            self.report["checks"].extend(dict(id=k, name=v, status="uncovered", reason="suite interrupted")
                                         for k, v in self.checks.items() if k not in done)
            if "optional" not in self.report:
                self.report["optional"] = hardware.probe(
                    self.tools["ffmpeg"], self.features["target"], self.features, self.out, execute=False
                ) + quality.limitations()
                for row in self.report["optional"]:
                    if row["scope"] == "hardware":
                        if "hwaccels" in self.features and row["compiled"] is False:
                            continue  # Preserve mandatory interface failures alongside the failed contract.
                        row.update(status="uncovered", category="disabled",
                                   reason="suite interrupted before hardware tests")
                        row.pop("stage", None)
                        if "hwaccels" not in self.features:
                            row["compiled"] = None
            self.report.update(report_totals(self.report["checks"], self.report["optional"]))
            print(json.dumps({**self.report["counts"], "hardware": self.report["hardware_summary"]["counts"]}))
            for name, data in (("features", self.features), ("tests", self.report)):
                (self.out / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n",
                                                       encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--samples", type=Path, required=True, help="pinned public test data")
    parser.add_argument("--hardware", action="store_true", help="exercise optional devices")
    args = parser.parse_args()
    os.environ["LC_ALL"] = "C"
    Suite(args.bin, args.target, args.version, args.out).verify(args.samples, args.hardware)


if __name__ == "__main__":
    main()
