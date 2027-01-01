"""Optional device exercises. Never infer hardware success from a codec listing."""

import json
import os
from pathlib import Path
import re
import subprocess
import time

NVIDIA_FLAGS = "--enable-ffnvcodec --enable-cuda-llvm --enable-nvenc --enable-nvdec --enable-cuvid".split()
WINDOWS_X64_FLAGS = ["--enable-libvpl", *NVIDIA_FLAGS, "--enable-amf"]
LINUX_FLAGS = ["--enable-v4l2-m2m", "--enable-libdrm", "--enable-vaapi", *NVIDIA_FLAGS]
LINUX_X64_FLAGS = ["--enable-libvpl"]

LABELS = {
    "passed": "通过", "environment": "环境不满足", "capability": "设备能力不支持",
    "runtime": "运行异常", "parameters": "参数兼容性问题", "output": "输出异常",
    "unverified": "未验证",
}

# Each operation specifies an actual decoder, encoder or hardware-backed filter.
# DXVA2 and D3D names refer to FFmpeg device types; the output pixel formats differ.
QSV = [("qsv", "encode", "h264_qsv"), ("qsv", "encode_pool64", "h264_qsv"),
       ("qsv", "decode", "h264_qsv"), ("qsv", "scale", "scale_qsv")]
NVIDIA = [
    ("nvenc", "encode", "h264_nvenc"), ("nvenc", "encode_av1", "av1_nvenc"),
    ("nvdec", "decode", "cuda"),
    ("cuvid", "decode", "h264_cuvid"), ("cuda", "scale", "scale_cuda"),
]
PLAN = {
    "windows": [
        ("dxva2", "decode", "dxva2_vld"), ("d3d11va", "decode", "d3d11"),
        ("d3d12va", "decode", "d3d12"), ("d3d11va", "scale", "scale_d3d11"),
        ("d3d12va", "scale", "scale_d3d12"), ("mf", "encode", "h264_mf"),
        ("d3d11va", "scale_upload", "scale_d3d11"), ("mf", "encode_av1", "av1_mf"),
        ("d3d12va", "encode_h264", "h264_d3d12va"), ("d3d12va", "encode_h264_bf0", "h264_d3d12va"),
        ("d3d12va", "encode_hevc", "hevc_d3d12va"), ("d3d12va", "encode_hevc_bf0", "hevc_d3d12va"),
        ("d3d12va", "encode_av1", "av1_d3d12va"),
    ],
    "windows-x64": [
        *QSV, *NVIDIA, ("amf", "encode", "h264_amf"),
        ("amf", "decode", "h264_amf"), ("amf", "scale", "vpp_amf"),
    ],
    "macos": [
        ("videotoolbox", "encode", "h264_videotoolbox"),
        ("videotoolbox", "decode", "videotoolbox_vld"),
        ("videotoolbox", "scale", "scale_vt"),
        ("audiotoolbox", "audio", "aac_at"),
    ],
    "linux": [
        ("v4l2m2m", "encode", "h264_v4l2m2m"), ("v4l2m2m", "decode", "h264_v4l2m2m"),
        ("vaapi", "encode", "h264_vaapi"), ("vaapi", "decode", "vaapi"),
        ("vaapi", "scale", "scale_vaapi"), *NVIDIA,
    ],
    "linux-x64": QSV,
}
FORMATS = {"dxva2": "dxva2_vld", "d3d11va": "d3d11", "d3d12va": "d3d12",
           "videotoolbox": "videotoolbox_vld", "cuda": "cuda", "qsv": "qsv", "vaapi": "vaapi"}


def missing_library(name):
    return (rf"(?:cannot|failed to|could not) (?:load|open) (?:dll )?['\"]?{name}\b"
            rf"|\b{name}['\"]? (?:failed to (?:open|load)|not found)"
            rf"|\b{name}: cannot open shared object file: No such file or directory")


# Only the isolated -init_hw_device probe can use device-creation diagnostics.
# FFmpeg also emits some of them after an unrelated error during processing.
NO_DEVICE = re.compile(
    r"\bno (?:such |capable |compatible |supported |available |valid )?devices?\b"
    r"|could not find a valid device|device creation failed: -19\b", re.I)
NO_DIRECTX = r"DXGI_ERROR_UNSUPPORTED|\b(?:0x)?887a0004\b|D3DERR_NOTAVAILABLE|\b(?:0x)?8876086a\b"
NO_D3D11 = (NO_DIRECTX + "|" + missing_library(r"(?:dxgi|d3d11)\.dll") +
            r"|failed to load d3d11 library|failed to find d3d11va adapter by vendor id")
NO_VAAPI = (missing_library(r"[\w-]+_drv_video\.so") +
            r"|no VA display found for (?:any default device|device /dev/dri/renderD\d+)\b"
            r"|no available render device\b|cannot open a VA display from DRM device"
            r"|vaGetDriverNames\(\) failed with unknown libva error"
            r"|vaGetDriverNameByIndex\(\) failed [^\n]+driver_name = \(null\)")
MISSING_DEVICE = {
    "cuda": missing_library(r"(?:nvcuda\.dll|libcuda\.so(?:\.1)?)") +
            r"|no cuda(?:[- ]capable)? devices?\b|could not dynamically load cuda\b"
            r"|CUDA_ERROR_(?:NO_DEVICE|INSUFFICIENT_DRIVER|SYSTEM_DRIVER_MISMATCH)",
    "vaapi": NO_VAAPI,
    # oneVPL selects an Intel adapter via D3D11 on Windows and VA-API on Linux.
    "qsv": NO_D3D11 + "|" + NO_VAAPI + "|" +
           missing_library(r"lib(?:vpl|mfxhw64|mfx-gen)(?:\.dll|\.so(?:\.\d+)*)") +
           r"|error creating a mfx session: -9\b|MFX_ERR_NOT_FOUND",
    "dxva2": NO_DIRECTX + "|" + missing_library(r"(?:d3d9|dxva2)\.dll"),
    "d3d11va": NO_D3D11,
    "d3d12va": NO_DIRECTX + "|" + missing_library(r"(?:dxgi|d3d12)\.dll") + r"|failed to load d3d12 library",
}

# Some backends open the codec runtime only in the operation itself. In
# particular, a working CUDA device doesn't guarantee an installed NVENC API.
NO_CUVID = missing_library(r"(?:nvcuvid\.dll|libnvcuvid\.so(?:\.1)?)")
MISSING_RUNTIME = {
    "nvenc": missing_library(r"(?:nvEncodeAPI(?:64)?\.dll|libnvidia-encode\.so(?:\.1)?)") +
             r"|driver does not support the required nvenc api version"
             r"|minimum required nvidia driver for nvenc|no nvenc capable devices found",
    "nvdec": NO_CUVID, "cuvid": NO_CUVID, "cuda": NO_CUVID,
    "amf": missing_library(r"amfrt64\.dll") + r"|no amf capable devices found",
    "mf": missing_library(r"mfplat\.dll") + r"|no (?:hardware )?encoder found|no matching (?:hardware )?MFT\b"
          r"|could not find (?:any MFT for the given media type|(?:a )?matching (?:encoder|MFT))\b"
          r"|MF_E_TOPO_CODEC_NOT_FOUND",
    "v4l2m2m": r"could not find a valid device|no such device",
    "videotoolbox": r"kVT(?:CouldNotFindVideo(?:En|De)coder|Video(?:En|De)coderNotAvailableNow)Err"
                    r"|hardware encoder is not available|cannot create compression session: -12908\b",
}


def device_type(backend):
    return "cuda" if backend in ("nvdec", "cuvid", "nvenc") else backend


SELECTED_DEVICE = re.compile(r"\bUsing device ([0-9a-f]{4}:[0-9a-f]{4} [^\r\n]+)", re.I)


def unavailable(backend, stage, message):
    """Only explicit, stage-specific evidence can excuse an attempted operation."""
    if stage == "init" and device_type(backend) in FORMATS:
        if NO_DEVICE.search(message):
            return True
        # Microsoft's software renderer can be enumerated alongside real adapters.
        # Require explicit selection in this failed device creation, never just its presence.
        if backend in ("d3d11va", "d3d12va") and re.search(r"Device creation failed: -\d+", message):
            selected = SELECTED_DEVICE.findall(message)
            if len(selected) == 1 and re.fullmatch(
                    r"1414:008c \(Microsoft Basic Render Driver\)\.?", selected[0].strip(), re.I):
                return True
        pattern = MISSING_DEVICE.get(device_type(backend))
    elif stage in ("encode", "decode", "scale"):
        pattern = MISSING_RUNTIME.get(backend)
    else:
        return False
    return pattern is not None and re.search(pattern, message, re.I) is not None


def operations(target):
    return PLAN[target.split("-")[0]] + PLAN.get(target, [])


def operation(action):
    return action.partition("_")[0]


def compiled(features, backend, action, name):
    action = operation(action)
    if action == "decode" and name in FORMATS.values():
        device = device_type(backend)
        return device in features.get("hwaccels", []) and device in features.get("h264_devices", [])
    if action == "audio":
        return all(name in features.get(k, []) for k in ("encoders", "decoders"))
    category = {"decode": "decoders", "encode": "encoders", "scale": "filters"}[action]
    return name in features.get(category, [])


def device_args(backend, adapter=None):
    device = device_type(backend)
    if device not in FORMATS:
        return []
    # Let FFmpeg find an accessible render node without an X server or a fixed GPU index.
    # QSV's hardware-only selector also filters by Intel vendor ID on its child device.
    selector = {"vaapi": ":,connection_type=drm", "qsv": ":hw_any"}.get(device, "")
    if adapter is not None and device in ("d3d11va", "d3d12va"):
        selector = f":{adapter}"
    return ["-init_hw_device", f"{device}=ess{selector}"]


HD = (1280, 720)
MAX_MAE = 12


def video_spec(action):
    if operation(action) == "scale":
        return (160, 120), 5
    if action in ("encode", "encode_pool64", "decode"):
        return (320, 240), 5
    return HD, 12


def check_frames(raw, reference, count=1):
    if not reference or len(raw) != len(reference) or len(raw) % count:
        raise ValueError(f"hardware output size {len(raw)}, expected {len(reference)}")
    size = len(raw) // count
    errors = []
    for i in range(count):
        frame = slice(i * size, (i + 1) * size)
        error = sum(abs(x - y) for x, y in zip(raw[frame], reference[frame])) / size
        if error > MAX_MAE:
            raise ValueError(f"frame {i + 1} luma error {error:.2f} exceeds {MAX_MAE}/255")
        errors.append(error)
    return round(sum(errors) / count, 3)


def inspect_mp4(run, filename, name, size, count):
    # A successful MFT invocation may still leave an unreadable or truncated MP4.
    data = run("-show_entries", "format=format_name:stream=codec_name,width,height,nb_frames",
               "-of", "json", filename, ffprobe=True)
    info = json.loads(data)
    codec = name.partition("_")[0]
    expected = dict(codec_name=codec, width=size[0], height=size[1], nb_frames=str(count))
    container = info.get("format") if isinstance(info, dict) else None
    if (not isinstance(container, dict) or "mp4" not in str(container.get("format_name", "")).split(",")
            or info.get("streams") != [expected]):
        raise ValueError(f"expected one {codec} MP4 stream {size} x {count} frames, got {info}")
    return dict(container="mp4", codec=codec)


def exercise(run, backend, action, name, references, adapter=None):
    if action == "audio":
        run("-f", "lavfi", "-i", "sine=frequency=880:duration=0.25", "-c:a", name, "hw.m4a")
        pcm = run("-c:a", name, "-i", "hw.m4a", "-ar", "48000", "-ac", "1", "-f", "s16le", "-")
        if not 20000 <= len(pcm) <= 32000 or len(set(pcm)) < 16:
            raise ValueError("invalid AudioToolbox AAC round trip")
        return {"pcm_bytes": len(pcm)}
    args = device_args(backend, adapter)
    size, count = video_spec(action)
    kind = operation(action)
    metrics = {"frames": count, "size": list(size)}
    filters = []
    if kind == "encode":
        options = {"mf": ["-hw_encoding", "1"], "videotoolbox": ["-allow_sw", "0"]}.get(backend, [])
        filename = f"{backend}-{action}.mp4"
        upload = "format=nv12"
        if backend in ("vaapi", "qsv", "d3d12va"):
            args += ["-filter_hw_device", "ess"]
            upload += ",hwupload"
        if action == "encode_pool64":
            upload += "=extra_hw_frames=64"
        if action.endswith("_bf0"):
            options += ["-bf", "0"]
        source, rate = ("hw-hd.mp4", "6M") if size == HD else ("hw-seed.mp4", "3M")
        run(*args, "-i", source, "-vf", upload, "-c:v", name, *options, "-b:v", rate, filename)
        metrics.update(inspect_mp4(run, filename, name, size, count))
        args = ["-hwaccel", "none", "-i", filename]
    elif action == "scale_upload":
        args += ["-filter_hw_device", "ess", "-i", "hw-seed.mp4"]
        filters = ["format=nv12", "hwupload", f"{name}=160:120:format=nv12", "hwdownload", "format=nv12"]
    elif action == "decode" and name not in FORMATS.values() and backend != "qsv":
        args += ["-c:v", name, "-i", "hw-seed.mp4"]
    elif backend == "amf":
        args += ["-i", "hw-seed.mp4"]
        filters = ["format=nv12", "vpp_amf=w=160:h=120:format=nv12", "hwdownload", "format=nv12"]
    else:
        device = device_type(backend)
        # A software fallback cannot pass hwdownload. Exercise a device frame end to end.
        args += ["-hwaccel", device, "-hwaccel_device", "ess",
                 "-hwaccel_output_format", FORMATS[device]]
        if device == "qsv":
            args += ["-c:v", "h264_qsv"]
        args += ["-i", "hw-seed.mp4"]
        if action == "scale":
            filters.append(f"{name}=160:120" + (":format=nv12" if name == "scale_d3d11" else ""))
        filters += ["hwdownload", "format=nv12"]
    pixels = run(*args, "-vf", ",".join(filters + ["format=gray"]), "-fps_mode", "passthrough",
                 "-f", "rawvideo", "-")
    metrics["luma_mae"] = check_frames(pixels, references[size], count)
    return metrics


def valid_metrics(action, name, metrics):
    if not isinstance(metrics, dict):
        return False
    if action == "audio":
        return type(metrics.get("pcm_bytes")) is int and 20000 <= metrics["pcm_bytes"] <= 32000
    size, count = video_spec(action)
    error = metrics.get("luma_mae")
    return (metrics.get("size") == list(size) and metrics.get("frames") == count
            and type(error) in (float, int) and 0 <= error <= MAX_MAE
            and (operation(action) != "encode" or
                 (metrics.get("container") == "mp4" and metrics.get("codec") == name.partition("_")[0])))


CAPABILITY = re.compile(r"current codec type is unsupported|driver does not support (?:requested features|any RC mode)"
                        r"|codec configuration not supported|unsupported device for codec", re.I)

PAIRS = (
    ("hw.qsv.encode", "hw.qsv.encode_pool64"),
    ("hw.d3d12va.encode_h264", "hw.d3d12va.encode_h264_bf0"),
    ("hw.d3d12va.encode_hevc", "hw.d3d12va.encode_hevc_bf0"),
)
CONTROLS = {**dict(PAIRS), **{right: left for left, right in PAIRS}}


def failure_category(backend, stage, message):
    if stage == "verify":
        return "output"
    if unavailable(backend, stage, message):
        return "environment"
    return "capability" if stage != "init" and CAPABILITY.search(message) else "runtime"


def passed_control(row, by_id):
    """Only compare a completed encoder experiment against its checked, same-device peer."""
    key = CONTROLS.get(row["id"])
    peer = by_id.get(key)
    if (not peer or row["stage"] != "encode" or row["status"] != "failed" or row.get("diagnostic")
            or row.get("runtime") != "ready" or not row.get("device") or not row.get("name")
            or any(peer.get(k) != row.get(k) for k in ("device", "adapter", "name", "runtime", "initialization"))
            or peer.get("status") != "passed" or peer.get("stage") != "verify"
            or peer.get("category") != "passed" or peer.get("compiled") is not True
            or not valid_metrics(key.split(".")[2], peer["name"], peer.get("metrics"))):
        return None
    return key


def classify_pairs(rows):
    by_id = {row["id"]: row for row in rows}
    for row in rows:
        if row["category"] in ("runtime", "capability") and (other := passed_control(row, by_id)):
            row.update(category="parameters", passed_control=other)


def valid_classification(row, by_id):
    """Check report evidence at packaging time, independently of the displayed totals."""
    _, backend, action = row["id"].split(".")
    status, stage, category = row.get("status"), row.get("stage"), row.get("category")
    runtime, diagnostic = row.get("runtime"), row.get("diagnostic")
    if row.get("compiled") is not True or (category != "parameters" and "passed_control" in row):
        return False
    if status == "passed":
        return (category == "passed" and stage == "verify" and runtime == "ready" and diagnostic is None
                and valid_metrics(action, row["name"], row.get("metrics")))
    reason = row.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return False
    attempt = "encode" if action == "audio" else operation(action)
    device = bool(device_args(backend))
    if stage not in ("init", attempt, "verify") or (stage == "init" and not device):
        return False
    if status == "skipped":
        return (diagnostic is None and category == "environment" and runtime == "unavailable"
                and unavailable(backend, stage, reason))
    ready = stage == "verify" or (stage == attempt and device)
    if status != "failed" or runtime != ("ready" if ready else "unknown"):
        return False
    if diagnostic == "timeout":
        return category == ("verification" if stage == "verify" else "runtime")
    if diagnostic == "system":
        return category == "verification"
    if diagnostic == "adapter":
        return category == "verification" and stage == "init" and "adapter" in row
    expected = failure_category(backend, stage, reason)
    if diagnostic is not None or expected == "environment":
        return False
    if control := passed_control(row, by_id):
        return category == "parameters" and row.get("passed_control") == control
    return category == expected


def summary(rows):
    """Count every planned operation. Collapse only shared prerequisites in diagnostics."""
    counts = dict.fromkeys(LABELS, 0)
    groups = {}
    for row in rows:
        category = row.get("category")
        if category not in LABELS:
            category = "unverified"  # Includes interrupted runs and blocking compile errors.
        counts[category] += 1
        if category == "passed":
            continue
        key = row["id"]
        stage, reason = row.get("stage", "disabled"), row.get("reason", "")
        if stage == "seed":
            key = (stage, category, reason)
        elif stage == "init" and row.get("diagnostic") not in ("timeout", "system"):
            backend = device_type(row["id"].split(".")[1])
            key = (stage, category, backend, row.get("adapter"), row.get("device"), row.get("initialization"), reason)
        group = groups.setdefault(key, dict(category=category, stage=stage, ids=[], reason=reason))
        group["ids"].append(row["id"])
    return dict(counts=counts, groups=list(groups.values()))


def probe(ffmpeg: Path, target, features, work: Path, execute=True, adapter=None):
    """The work directory must be a new, dedicated temporary directory."""
    rows, references, devices = [], {}, {}
    env = os.environ.copy()
    env.pop("FFREPORT", None)

    def run(*args, ffprobe=False, init=False, readback=False, evidence=None):
        if ffprobe:
            command = [str(ffmpeg.with_name("ffprobe" + ffmpeg.suffix).resolve()), "-v", "error"]
        else:
            command = [str(ffmpeg.resolve()), "-nostdin", "-n", "-hide_banner", "-v",
                       "verbose" if init else "error", "-xerror", "-abort_on", "empty_output"]
        if evidence is not None:
            # Device tests use synthetic files with fixed names. Do not record the local executable path.
            call = dict(stage=evidence["stage"], argv=[Path(command[0]).name, *command[1:], *args])
            evidence.setdefault("commands", []).append(call)
        proc = subprocess.run([*command, *args], capture_output=True, cwd=work, timeout=30, env=env)
        message = (proc.stderr or b"").decode(errors="replace").strip()
        if evidence is not None:
            call["exit"] = proc.returncode
            if message and not init and not proc.returncode and not (readback or ffprobe):
                call["stderr"] = message
        if proc.returncode or (message and (ffprobe or readback)):
            error = f"{'ffprobe' if ffprobe else 'ffmpeg'} exit {proc.returncode}"
            raise RuntimeError(f"{error}: {message}" if message else error)
        return message if init else proc.stdout

    plan = operations(target)
    if execute:
        run("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=0.2", "-c:v", "libx264",
            "-preset", "ultrafast", "-pix_fmt", "yuv420p", "hw-seed.mp4")
        seeds = [("hw-seed.mp4", (320, 240), 5), ("hw-seed.mp4", (160, 120), 5)]
        if any(a.startswith("encode_") and video_spec(a)[0] == HD for _, a, _ in plan):
            run("-f", "lavfi", "-i", "testsrc2=s=1280x720:r=25", "-frames:v", "12", "-c:v", "libx264",
                "-preset", "ultrafast", "-pix_fmt", "yuv420p", "hw-hd.mp4")
            seeds.append(("hw-hd.mp4", HD, 12))
        for filename, (w, h), count in seeds:
            ref = run("-i", filename, "-vf", f"scale={w}:{h},format=gray",
                      "-fps_mode", "passthrough", "-f", "rawvideo", "-")
            if len(ref) != w * h * count or max(ref) - min(ref) < 80:
                raise ValueError("invalid software reference for device test")
            references[w, h] = ref
    for backend, action, name in plan:
        item = dict(id=f"hw.{backend}.{action}", name=name, scope="hardware", status="skipped",
                    compiled=compiled(features, backend, action, name), runtime="unknown")
        rows.append(item)
        if not item["compiled"]:
            item.update(status="failed", stage="compile", category="build",
                        reason=f"required {backend} {action} interface not compiled: {name}")
            continue
        if not execute:
            item.update(stage="disabled", category="disabled", reason="device tests disabled for this run")
            continue
        start = time.monotonic()
        try:
            device = tuple(device_args(backend, adapter))
            if device:
                item["stage"] = "init"
                item["initialization"] = item["id"]
                if adapter is not None and backend in ("d3d11va", "d3d12va"):
                    item["adapter"] = adapter
                if device not in devices:
                    try:
                        log = run(*device, "-f", "lavfi", "-i", "color=s=32x32:d=0.1", "-f", "null", "-",
                                  init=True, evidence=item)
                        match = SELECTED_DEVICE.search(log)
                        devices[device] = (match[1].strip() if match else None, None, item["id"])
                    except RuntimeError as exc:
                        devices[device] = (None, str(exc), item["id"])
                selected, error, item["initialization"] = devices[device]
                if error:
                    raise RuntimeError(error)
                if selected:
                    item["device"] = selected
                elif "adapter" in item:
                    # An absent DXGI adapter can cause implicit selection of the default device.
                    raise ValueError(f"cannot confirm selection of {backend} adapter {adapter}")
                item["runtime"] = "ready"

            def operate(*args, ffprobe=False):
                output = run(*args, ffprobe=ffprobe, readback=item["stage"] == "verify", evidence=item)
                # Any following command is a readback of the newly encoded file.
                # Neither that command nor the output checks can justify a skip.
                if item["stage"] == "encode":
                    item["encode_exit"] = 0
                item.update(runtime="ready", stage="verify")
                return output

            item["stage"] = "encode" if action == "audio" else operation(action)
            metrics = exercise(operate, backend, action, name, references, adapter)
            item.update(status="passed", category="passed", runtime="ready", metrics=metrics)
        except RuntimeError as exc:
            category = failure_category(backend, item["stage"], str(exc))
            if category == "environment":
                item.update(status="skipped", category="environment", runtime="unavailable", reason=str(exc))
            else:
                item.update(status="failed", category=category, reason=str(exc))
        except subprocess.TimeoutExpired as exc:
            stderr = (exc.stderr or b"").decode(errors="replace").strip()
            category = "verification" if item["stage"] == "verify" else "runtime"
            item.update(status="failed", category=category, diagnostic="timeout",
                        reason=f"Timed out after {exc.timeout} seconds\n{stderr}".strip())
        except OSError as exc:
            item.update(status="failed", category="verification", diagnostic="system", reason=str(exc))
        except ValueError as exc:
            if item["stage"] == "verify":
                item.update(status="failed", category="output", reason=str(exc))
            else:
                item.update(status="failed", category="verification", diagnostic="adapter", reason=str(exc))
        item["seconds"] = round(time.monotonic() - start, 4)
    classify_pairs(rows)
    return rows
