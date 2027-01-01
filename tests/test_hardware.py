"""Device regression tests using only simulated FFmpeg invocations."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from scripts import hardware

if __package__:
    from .test_verify import features
else:
    from test_verify import features


def pixels(width=320, height=240):
    return b"\x20\xcc" * (width * height * (12 if (width, height) == hardware.HD else 5) // 2)


def mp4(codec="h264", size=(320, 240), count=5):
    stream = dict(codec_name=codec, width=size[0], height=size[1], nb_frames=str(count))
    return json.dumps({"streams": [stream], "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}}).encode()


class HardwareTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.ffmpeg = self.work / "ffmpeg"

    def probe_one(self, target, backend, action, *responses):
        """Supply stdout bytes on success or a stderr string on failure, after the CPU references."""
        spec, = (op for op in hardware.operations(target) if op[:2] == (backend, action))
        seeds = [b"", pixels(), pixels(160, 120)]
        if action.startswith("encode_") and hardware.video_spec(action)[0] == hardware.HD:
            seeds = [b"", b"", pixels(), pixels(160, 120), pixels(*hardware.HD)]
        replies = [subprocess.CompletedProcess([], 1, b"", response.encode())
                   if isinstance(response, str) else subprocess.CompletedProcess([], 0, response)
                   for response in (*seeds, *responses)]
        with patch.object(hardware, "operations", return_value=[spec]), \
                patch("scripts.hardware.subprocess.run", side_effect=replies):
            row, = hardware.probe(self.ffmpeg, target, features(target), self.work)
        self.assertTrue(hardware.valid_classification(row, {row["id"]: row}), row)
        return row

    @patch("scripts.hardware.subprocess.run")
    def test_listing_alone_never_counts_as_success(self, run):
        for target in ("windows-x64", "windows-arm64", "linux-x64", "linux-arm64", "macos-arm64"):
            data = features(target)
            rows = hardware.probe(self.ffmpeg, target, data, self.work, execute=False)
            self.assertTrue(rows)
            self.assertEqual(len({r["id"] for r in rows}), len(rows))
            self.assertEqual(hardware.summary(rows)["counts"]["unverified"], len(rows))
            for row in rows:
                self.assertTrue(row["compiled"])
                self.assertEqual(row["runtime"], "unknown")
                self.assertEqual(row["status"], "skipped")
                self.assertEqual(row["stage"], "disabled")
                self.assertTrue(row["reason"])
        for target, backend, device in (("windows-x64", "nvdec", "cuda"), ("linux-arm64", "vaapi", "vaapi"),
                                        ("linux-x64", "nvdec", "cuda")):
            data = features(target)
            data["h264_devices"].remove(device)
            rows = hardware.probe(self.ffmpeg, target, data, self.work, execute=False)
            missing = next(r for r in rows if r["id"] == f"hw.{backend}.decode")
            self.assertFalse(missing["compiled"])
            self.assertEqual(missing["status"], "failed")
            self.assertEqual(missing["stage"], "compile")
            self.assertIn(device, missing["reason"])
        run.assert_not_called()

    def test_headless_linux_records_each_absence_and_reuses_initialization(self):
        def headless(command, **kwargs):
            if "libx264" in command:
                return subprocess.CompletedProcess(command, 0, b"")
            if "-init_hw_device" in command:
                self.assertIn("null", command)
                selector = command[command.index("-init_hw_device") + 1]
                message = {
                    "cuda=ess": b"Cannot load libcuda.so.1",
                    "vaapi=ess:,connection_type=drm": b"No VA display found for any default device.",
                    "qsv=ess:hw_any": b"No VA display found for any default device.",
                }[selector]
                return subprocess.CompletedProcess(command, 1, b"", message)
            if "h264_v4l2m2m" in command:
                return subprocess.CompletedProcess(command, 1, b"", b"Could not find a valid device")
            vf = command[command.index("-vf") + 1]
            self.assertTrue(vf.startswith("scale="))
            if "1280:720" in vf:
                return subprocess.CompletedProcess(command, 0, pixels(*hardware.HD))
            return subprocess.CompletedProcess(command, 0, pixels() if "320:240" in vf else pixels(160, 120))

        for target in ("linux-x64", "linux-arm64"):
            with self.subTest(target=target), patch("scripts.hardware.subprocess.run", side_effect=headless) as run:
                rows = hardware.probe(self.ffmpeg, target, features(target), self.work)
                expected = {"v4l2m2m.encode", "v4l2m2m.decode", "vaapi.encode", "vaapi.decode", "vaapi.scale",
                            "nvenc.encode", "nvenc.encode_av1", "nvdec.decode", "cuvid.decode", "cuda.scale"}
                if target == "linux-x64":
                    expected.update(["qsv.encode", "qsv.encode_pool64", "qsv.decode", "qsv.scale"])
                self.assertEqual({r["id"] for r in rows}, {"hw." + name for name in expected})
                inits = sum("-init_hw_device" in call.args[0] for call in run.call_args_list)
                self.assertEqual(inits, 3 if target == "linux-x64" else 2)
                original = json.dumps(rows)
                result = hardware.summary(rows)
                self.assertEqual(json.dumps(rows), original)
                self.assertEqual(result["counts"]["environment"], len(rows))
                self.assertEqual(len(result["groups"]), inits + 2)  # Two independent V4L2 operations.
                self.assertCountEqual((i for group in result["groups"] for i in group["ids"]),
                                      (r["id"] for r in rows))
                cuda, = [g for g in result["groups"] if "hw.cuda.scale" in g["ids"]]
                self.assertEqual(cuda["stage"], "init")
                self.assertEqual(len(cuda["ids"]), 5)
                self.assertIn("Cannot load libcuda.so.1", cuda["reason"])
                affected = [r for r in rows if r["id"] in cuda["ids"]]
                self.assertEqual({r["initialization"] for r in affected}, {cuda["ids"][0]})
                self.assertEqual(sum(len(r.get("commands", [])) for r in affected), 1)
                self.assertIn("cuda=ess", affected[0]["commands"][0]["argv"])
                for row in rows:
                    _, backend, action = row["id"].split(".")
                    self.assertTrue(row["compiled"])
                    self.assertEqual((row["status"], row["runtime"]), ("skipped", "unavailable"))
                    self.assertEqual(row["stage"], action if backend == "v4l2m2m" else "init")
                    self.assertTrue(hardware.unavailable(backend, row["stage"], row["reason"]))

    def test_missing_driver_and_incorrect_output_are_distinct(self):
        def fake(command, **kwargs):
            if "libx264" in command:
                return subprocess.CompletedProcess(command, 0, b"")
            if "-vf" in command:
                vf = command[command.index("-vf") + 1]
                if vf.startswith("scale="):
                    if "1280:720" in vf:
                        return subprocess.CompletedProcess(command, 0, pixels(*hardware.HD))
                    reference = pixels() if "320:240" in vf else pixels(160, 120)
                    return subprocess.CompletedProcess(command, 0, reference)
            if "cuda=ess" in command:
                return subprocess.CompletedProcess(command, 1, b"", b"Cannot load nvcuda.dll")
            if "-init_hw_device" in command and "null" in command:
                return subprocess.CompletedProcess(command, 0, b"")
            if "h264_amf" in command:
                return subprocess.CompletedProcess(command, 1, b"", b"malformed output")
            return subprocess.CompletedProcess(command, 0, b"bad pixels")

        with patch("scripts.hardware.subprocess.run", side_effect=fake) as run:
            rows = hardware.probe(self.ffmpeg, "windows-x64", features("windows-x64"), self.work)
        self.assertIn("libx264", run.call_args_list[0].args[0])
        self.assertEqual(sum("cuda=ess" in c.args[0] for c in run.call_args_list), 1)
        results = {r["id"]: r for r in rows}
        for key in ("hw.nvenc.encode", "hw.nvdec.decode", "hw.cuda.scale", "hw.cuvid.decode"):
            self.assertEqual(results[key]["runtime"], "unavailable")
            self.assertEqual(results[key]["status"], "skipped")
            self.assertEqual(results[key]["stage"], "init")
            self.assertIn("nvcuda.dll", results[key]["reason"])
        self.assertEqual(results["hw.amf.encode"]["status"], "failed")
        self.assertEqual(results["hw.d3d11va.decode"]["runtime"], "ready")
        self.assertEqual(results["hw.d3d11va.decode"]["status"], "failed")
        self.assertEqual(results["hw.d3d11va.decode"]["stage"], "verify")

    def test_known_device_and_runtime_absences_are_skipped_with_evidence(self):
        cases = [
            ("linux-x64", "v4l2m2m", "decode", "Could not find a valid device"),
            ("linux-arm64", "vaapi", "decode", "No VA display found for device /dev/dri/renderD129."),
            ("linux-x64", "vaapi", "encode", "libva: vaGetDriverNames() failed with unknown libva error"),
            ("linux-x64", "qsv", "encode", "Error creating a MFX session: -9."),
            ("linux-x64", "qsv", "scale", "Cannot load libmfx-gen.so.1.2"),
            ("linux-x64", "qsv", "decode",
             "iHD_drv_video.so: cannot open shared object file: No such file or directory"),
            ("linux-x64", "cuda", "scale", "Could not dynamically load CUDA"),
            ("linux-arm64", "nvenc", "encode", "cuInit(0) failed -> CUDA_ERROR_NO_DEVICE: no CUDA-capable device"),
            ("linux-x64", "nvenc", "encode", b"", "Cannot load libnvidia-encode.so.1"),
            ("linux-arm64", "nvdec", "decode", b"", "Cannot load libnvcuvid.so.1"),
            ("linux-x64", "cuvid", "decode", b"", "Cannot load libnvcuvid.so.1"),
            ("linux-arm64", "cuda", "scale", b"", "Cannot load libnvcuvid.so.1"),
            ("macos-arm64", "videotoolbox", "encode", b"", "cannot create compression session: -12908"),
            ("windows-x64", "qsv", "scale", "Error creating a MFX session: -9."),
            ("windows-x64", "qsv", "encode", "Failed to find d3d11va adapter by vendor id 0x8086"),
            ("windows-x64", "d3d11va", "decode", "Failed to load D3D11 library or its functions"),
            ("windows-x64", "d3d12va", "decode", "Failed to load D3D12 library or its functions"),
            ("windows-x64", "dxva2", "decode", "Device creation failed: -19."),
            ("windows-x64", "d3d12va", "decode", "Failed to create D3D12 device: 0x887a0004"),
            ("windows-x64", "amf", "encode", "DLL amfrt64.dll failed to open"),
            ("windows-x64", "mf", "encode", "No hardware encoder found"),
            ("windows-x64", "mf", "encode", "DLL mfplat.dll failed to open"),
            ("windows-x64", "mf", "encode", "could not find any MFT for the given media type"),
            ("windows-x64", "nvdec", "decode", b"", "Cannot load nvcuvid.dll"),
            ("windows-x64", "nvenc", "encode", b"",
             "Driver does not support the required nvenc API version. Required: 13.1 Found: 13.0"),
        ]
        for target, backend, action, *responses in cases:
            with self.subTest(backend=backend):
                row = self.probe_one(target, backend, action, *responses)
                self.assertEqual(row["status"], "skipped")
                self.assertEqual(row["runtime"], "unavailable")
                self.assertIn(responses[-1], row["reason"])

    def test_absence_evidence_is_limited_to_its_backend_and_stage(self):
        for backend, stage, message in (
            ("d3d11va", "init", "Could not create the D3D11 device (80070057)"),
            ("qsv", "init", "Cannot load nvcuda.dll"),
            ("cuvid", "decode", "Cannot load nvcuda.dll"),
            ("nvenc", "encode", "Cannot load nvcuvid.dll"),
            ("nvenc", "encode", "Cannot load libnvcuvid.so.1"),
            ("nvdec", "init", "No VA display found for any default device."),
            ("nvdec", "decode", "Cannot load libnvidia-encode.so.1"),
            ("cuda", "init", "Cannot init CUDA: invalid context flags"),
            ("vaapi", "init", "Failed to initialise VAAPI connection: 2 (resource allocation failed)."),
            ("vaapi", "init", "Cannot load libcuda.so.1"),
            ("vaapi", "decode", "No VA display found for any default device."),
            ("qsv", "encode", "Error creating a MFX session: -9."),
            ("qsv", "init", "Error creating a MFX session: -3."),
            ("amf", "init", "No device available"),
            ("amf", "disabled", "Cannot load amfrt64.dll"),
        ):
            with self.subTest(backend=backend, stage=stage):
                self.assertFalse(hardware.unavailable(backend, stage, message))

    def test_preserve_complete_diagnostic_after_device_initialization(self):
        detail = "stage information " * 150 + "driver rejected surface with E_INVALIDARG"
        row = self.probe_one("windows-x64", "d3d11va", "scale", b"", detail)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["runtime"], "ready")
        self.assertEqual(row["reason"], "ffmpeg exit 1: " + detail)

    def test_software_adapter_must_be_selected_on_this_failed_initialization(self):
        selected = "[D3D12VA @ 0123] Using device 1414:008c (Microsoft Basic Render Driver).\r\r\n"
        error = "Device creation failed: -22.\nError parsing global options: Invalid argument"
        row = self.probe_one("windows-arm64", "d3d12va", "decode", selected + error)
        self.assertEqual((row["category"], row["status"]), ("environment", "skipped"))
        for msg in (selected, error, selected.replace("Using", "Available") + error,
                    selected + "Using device 8086:1234 (Intel).\n" + error,
                    selected.replace("1414:008c", "1414:0040") + error):
            self.assertFalse(hardware.unavailable("d3d12va", "init", msg))
        self.assertFalse(hardware.unavailable("d3d12va", "encode", selected + error))
        self.assertFalse(hardware.unavailable("qsv", "init", selected + error))
        self.assertFalse(hardware.unavailable("dxva2", "decode", selected + error))
        row = self.probe_one("windows-arm64", "d3d12va", "decode", b"", selected + error)
        self.assertEqual(row["category"], "runtime")

    def test_init_errors_group_only_shared_prerequisites_and_preserve_affected_ids(self):
        rows = [dict(id=f"hw.d3d11va.{op}", category="runtime", stage="init", status="failed",
                     reason="unknown error", adapter=0) for op in ("decode", "scale", "scale_upload")]
        rows.extend([dict(rows[0], id="hw.d3d12va.decode"),
                     dict(rows[0], id="hw.d3d12va.scale", adapter=1),
                     dict(rows[0], id="hw.d3d12va.encode_hevc", reason="different"),
                     dict(rows[0], id="hw.d3d12va.encode_h264", stage="encode"),
                     dict(rows[0], id="hw.d3d12va.encode_h264_bf0", stage="encode")])
        result = hardware.summary(rows)
        self.assertEqual(result["counts"]["runtime"], 8)
        self.assertEqual(len(result["groups"]), 6)
        self.assertEqual(result["groups"][0]["ids"], [r["id"] for r in rows[:3]])
        self.assertTrue(all(len(g["ids"]) == 1 for g in result["groups"][1:]))
        incomplete = [dict(id="hw.dxva2.decode", category="disabled", status="uncovered", reason="interrupted"),
                      dict(id="hw.qsv.encode", stage="compile", category="build", status="failed", reason="missing")]
        incomplete.extend(dict(id=f"hw.d3d11va.{a}", stage="seed", status="failed", reason="reference",
                               category="verification") for a in ("scale", "decode"))
        result = hardware.summary(incomplete)
        self.assertEqual(result["counts"]["unverified"], 4)
        self.assertEqual([g["stage"] for g in result["groups"]], ["disabled", "compile", "seed"])
        self.assertEqual(len(result["groups"][-1]["ids"]), 2)

    def test_timeout_does_not_prove_a_missing_device_or_invalid_output(self):
        command = ["ffmpeg", "-i", "in"]
        timeout = subprocess.TimeoutExpired(command, 30, stderr=b"Device creation failed: -19.")
        spec = ("amf", "encode", "h264_amf")
        for stage, category in [("encode", "runtime"), ("verify", "verification")]:
            replies = [subprocess.CompletedProcess([], 0, data) for data in (b"", pixels(), pixels(160, 120))]
            if stage == "verify":
                replies.append(subprocess.CompletedProcess([], 0, b""))
            replies.append(timeout)
            with patch.object(hardware, "operations", return_value=[spec]), \
                    patch("scripts.hardware.subprocess.run", side_effect=replies):
                row, = hardware.probe(self.ffmpeg, "windows-x64", features("windows-x64"), self.work)
            self.assertEqual((row["status"], row["stage"], row["category"]), ("failed", stage, category))
            self.assertIn("Device creation failed: -19.", row["reason"])
            self.assertTrue(hardware.valid_classification(row, {row["id"]: row}))
            self.assertEqual(hardware.summary([row])["counts"]["unverified"], int(stage == "verify"))

    def test_repeated_init_timeouts_are_distinct_attempts(self):
        plan = [("nvdec", "decode", "cuda"), ("cuda", "scale", "scale_cuda")]
        timeout = subprocess.TimeoutExpired([str(self.ffmpeg), "-init_hw_device", "cuda=ess"], 30)
        replies = [subprocess.CompletedProcess([], 0, p) for p in (b"", pixels(), pixels(160, 120))]
        replies.extend([timeout, timeout])
        with patch.object(hardware, "operations", return_value=plan), \
                patch("scripts.hardware.subprocess.run", side_effect=replies):
            rows = hardware.probe(self.ffmpeg, "linux-x64", features("linux-x64"), self.work)
        self.assertEqual(len(hardware.summary(rows)["groups"]), 2)
        for row in rows:
            self.assertEqual(row["initialization"], row["id"])
            self.assertEqual(row["category"], "runtime")
            self.assertEqual(row["commands"][0]["stage"], "init")
            self.assertNotIn("exit", row["commands"][0])
            self.assertNotIn(str(self.work), str(row))

    def test_ambiguous_errors_and_operation_failures_are_never_skipped(self):
        for backend, action, message in (
            ("d3d11va", "decode", "Could not create the texture (80070057)"),
            ("cuda", "scale", "Function not implemented"),
            ("nvdec", "decode", "Output format not supported by filter"),
            ("qsv", "encode", "Device creation failed: -19"),
            ("nvenc", "encode", "Failed to create encoder session"),
            ("amf", "scale", "amfrt64.dll: failed to submit surface"),
            ("mf", "encode", "MFTEnumEx: invalid argument"),
        ):
            with self.subTest(backend=backend):
                init = [b""] if hardware.device_args(backend) else []
                row = self.probe_one("windows-x64", backend, action, *init, message)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["stage"], action)
                if init:
                    self.assertEqual(row["runtime"], "ready")
                self.assertIn(message, row["reason"])
        row = self.probe_one("windows-x64", "cuda", "scale", "Unrecognized option 'init_hw_device'")
        self.assertEqual((row["stage"], row["status"]), ("init", "failed"))

    def test_readback_and_invalid_metrics_cannot_be_excused_by_driver_text(self):
        for output in ("DLL amfrt64.dll failed to open", b"", bytes(len(pixels()))):
            row = self.probe_one("windows-x64", "amf", "encode", b"", mp4(), output)
            self.assertEqual((row["status"], row["runtime"], row["stage"]), ("failed", "ready", "verify"))
            self.assertTrue(row["reason"])
        row = self.probe_one("windows-x64", "amf", "encode", b"", mp4(), pixels())
        self.assertEqual((row["status"], row["runtime"], row["stage"]), ("passed", "ready", "verify"))
        self.assertEqual(row["metrics"]["luma_mae"], 0)
        self.assertEqual([call["stage"] for call in row["commands"]], ["encode", "verify", "verify"])
        self.assertEqual([c["argv"][0] for c in row["commands"]], ["ffmpeg", "ffprobe", "ffmpeg"])
        self.assertTrue(all(c["exit"] == 0 for c in row["commands"]))
        self.assertNotIn(str(self.work), str(row))

    def test_linux_device_failures_are_not_skips(self):
        for backend, action, responses, stage in (
            ("vaapi", "scale", ("Invalid connection type drm.",), "init"),
            ("vaapi", "decode", (b"", "Failed to transfer data from hardware frame"), "decode"),
            ("qsv", "encode", (b"", b"", mp4(), "No VA display found for any default device."), "verify"),
            ("cuda", "scale", (b"", "Failed to load CUDA module"), "scale"),
            ("nvenc", "encode", (b"", b"", mp4(), b"bad pixels"), "verify"),
        ):
            with self.subTest(backend=backend, action=action):
                row = self.probe_one("linux-x64", backend, action, *responses)
                self.assertEqual((row["status"], row["stage"]), ("failed", stage))
                self.assertTrue(row["reason"])

    def test_device_scale_and_decode_require_explicit_hardware_transfer(self):
        for backend, action, name in hardware.operations("linux-x64"):
            if backend not in ("vaapi", "qsv", "cuda", "nvdec") or action.startswith("encode"):
                continue
            size = (160, 120) if action == "scale" else (320, 240)
            device = "cuda" if backend == "nvdec" else backend
            raw = pixels(*size)
            run = Mock(return_value=raw)
            metrics = hardware.exercise(run, backend, action, name, {size: raw})
            args = run.call_args.args
            self.assertEqual(args[args.index("-hwaccel") + 1], device)
            self.assertEqual(args[args.index("-hwaccel_device") + 1], "ess")
            self.assertEqual(args[args.index("-hwaccel_output_format") + 1], device)
            if device == "qsv":
                self.assertEqual(args[args.index("-c:v") + 1], "h264_qsv")
            filters = args[args.index("-vf") + 1]
            self.assertIn("hwdownload", filters)
            if action == "scale":
                self.assertIn(f"scale_{device}=160:120,hwdownload", filters)
            self.assertEqual(metrics["luma_mae"], 0)
            self.assertEqual(metrics["frames"], 5)

    def test_media_foundation_zero_exit_requires_valid_mp4_and_all_decoded_frames(self):
        for invalid in ("moov atom not found", b"{}", mp4("hevc", hardware.HD, 12),
                        mp4("av1", hardware.HD, 11), mp4("av1", (720, 1280), 12)):
            with self.subTest(invalid=invalid):
                row = self.probe_one("windows-x64", "mf", "encode_av1", b"", invalid)
                self.assertEqual((row["status"], row["category"], row["stage"]), ("failed", "output", "verify"))
                self.assertEqual(row["encode_exit"], 0)
                self.assertEqual(row["runtime"], "ready")
        valid = mp4("av1", hardware.HD, 12)
        row = self.probe_one("windows-x64", "mf", "encode_av1", b"", valid, pixels(*hardware.HD)[:-1])
        self.assertEqual(row["category"], "output")
        self.assertIn("output size", row["reason"])
        row = self.probe_one("windows-x64", "mf", "encode_av1", "No hardware encoder found")
        self.assertEqual((row["status"], row["category"]), ("skipped", "environment"))

    def test_probe_error_message_on_zero_exit_and_missing_interface(self):
        spec = ("mf", "encode_av1", "av1_mf")
        data = features("windows-x64")
        replies = [subprocess.CompletedProcess([], 0, part) for part in
                   (b"", b"", pixels(), pixels(160, 120), pixels(*hardware.HD), b"")]
        replies.append(subprocess.CompletedProcess([], 0, mp4("av1", hardware.HD, 12), b"invalid OBU"))
        with patch.object(hardware, "operations", return_value=[spec]), \
                patch("scripts.hardware.subprocess.run", side_effect=replies) as run:
            row, = hardware.probe(self.ffmpeg, "windows-x64", data, self.work)
            self.assertEqual(Path(run.call_args.args[0][0]).name, "ffprobe")
            self.assertIn("invalid OBU", row["reason"])
            self.assertEqual((row["status"], row["category"]), ("failed", "output"))
            data["encoders"].remove("av1_mf")
            row, = hardware.probe(self.ffmpeg, "windows-x64", data, self.work, execute=False)
            self.assertEqual((row["status"], row["category"]), ("failed", "build"))

    def test_frame_damage_is_not_averaged_away(self):
        reference = bytes([50] * 100)
        bad = bytes([90] * 20) + reference[20:]
        self.assertLess(hardware.check_frames(bad, reference), hardware.MAX_MAE)
        with self.assertRaisesRegex(ValueError, "frame 1"):
            hardware.check_frames(bad, reference, 5)

    def test_d3d11_decode_and_both_scale_inputs_are_independent(self):
        for action, name in (("decode", "d3d11"), ("scale", "scale_d3d11"), ("scale_upload", "scale_d3d11")):
            size, _ = hardware.video_spec(action)
            raw = pixels(*size)
            run = Mock(return_value=raw)
            hardware.exercise(run, "d3d11va", action, name, {size: raw}, adapter=1)
            command = run.call_args.args
            vf = command[command.index("-vf") + 1]
            self.assertIn("d3d11va=ess:1", command)
            self.assertEqual("-hwaccel" in command, action != "scale_upload")
            self.assertEqual("hwupload" in vf, action == "scale_upload")
            self.assertEqual("scale_d3d11" in vf, action != "decode")
            self.assertIn("hwdownload", vf)

    def test_selecting_an_unconfirmed_adapter_cannot_pass_on_the_default_device(self):
        replies = [subprocess.CompletedProcess([], 0, data) for data in (b"", pixels(), pixels(160, 120), b"")]
        with patch.object(hardware, "operations", return_value=[("d3d12va", "decode", "d3d12")]), \
                patch("scripts.hardware.subprocess.run", side_effect=replies) as run:
            row, = hardware.probe(self.ffmpeg, "windows-x64", features("windows-x64"), self.work, adapter=55)
        self.assertIn("d3d12va=ess:55", run.call_args.args[0])
        self.assertEqual((row["status"], row["category"]), ("failed", "verification"))
        self.assertNotIn(":55", str(hardware.device_args("qsv", 55)))

    def test_controls_only_change_the_under_test_parameter_and_output_name(self):
        for backend, base, control, name in (
            ("qsv", "encode", "encode_pool64", "h264_qsv"),
            ("d3d12va", "encode_h264", "encode_h264_bf0", "h264_d3d12va"),
            ("d3d12va", "encode_hevc", "encode_hevc_bf0", "hevc_d3d12va"),
        ):
            commands = []
            for action in (base, control):
                run = Mock(side_effect=RuntimeError("capture encode command"))
                with self.assertRaisesRegex(RuntimeError, "capture"):
                    hardware.exercise(run, backend, action, name, {})
                commands.append(list(run.call_args.args))
            default, variant = commands
            self.assertNotEqual(default.pop(), variant.pop())
            self.assertNotIn("-bf", default)
            self.assertIn("format=nv12,hwupload", default)
            if backend == "qsv":
                variant[variant.index("format=nv12,hwupload=extra_hw_frames=64")] = "format=nv12,hwupload"
            else:
                offset = variant.index("-bf")
                self.assertEqual(variant.pop(offset + 1), "0")
                variant.pop(offset)
            self.assertEqual(default, variant)

    def test_parameters_require_a_passed_control_and_never_mask_output_errors(self):
        for key, peer in (("hw.qsv.encode_pool64", "hw.qsv.encode"),
                          ("hw.d3d12va.encode_hevc", "hw.d3d12va.encode_hevc_bf0")):
            qsv = key.startswith("hw.qsv.")
            name = "h264_qsv" if qsv else "hevc_d3d12va"
            size, frames = hardware.video_spec(peer.split(".")[2])
            metrics = dict(size=list(size), frames=frames, codec=name.partition("_")[0], container="mp4", luma_mae=2)
            common = dict(name=name, device="test GPU", adapter=1, runtime="ready", compiled=True)
            failed = dict(common, id=key, status="failed", stage="encode", category="runtime", reason="the error")
            control = dict(common, id=peer, status="skipped", stage="init", category="environment")
            hardware.classify_pairs([failed, control])
            self.assertEqual(failed["category"], "runtime")
            control.update(stage="verify", category="passed", status="passed", metrics=metrics)
            for mismatch in (dict(device="other GPU"), dict(adapter=0), dict(name="other encoder"),
                             dict(initialization="different attempt"),
                             dict(metrics=dict(metrics, frames=0)), dict(runtime="unknown"), dict(compiled=False)):
                wrong = dict(control, **mismatch)
                hardware.classify_pairs([failed, wrong])
                self.assertEqual(failed["category"], "runtime")
                fake = dict(failed, category="parameters", passed_control=peer)
                self.assertFalse(hardware.valid_classification(fake, {key: fake, peer: wrong}))
            damaged = dict(failed, category="output", stage="verify", reason="no devices")
            hardware.classify_pairs([damaged, control])
            self.assertEqual(damaged["category"], "output")
            self.assertTrue(hardware.valid_classification(damaged, {key: damaged, peer: control}))
            for forged in ("capability", "parameters", "runtime", "verification", "environment"):
                self.assertFalse(hardware.valid_classification(dict(damaged, category=forged), {peer: control}))
            hardware.classify_pairs([failed, control])
            self.assertEqual((failed["status"], failed["category"], failed["passed_control"], failed["reason"]),
                             ("failed", "parameters", peer, "the error"))
            self.assertTrue(hardware.valid_classification(failed, {key: failed, peer: control}))
            self.assertFalse(hardware.valid_classification(dict(failed, passed_control="x"), {peer: control}))
            result = hardware.summary([failed, control])
            self.assertEqual(result["counts"]["parameters"], 1)
            self.assertEqual(result["counts"]["passed"], 1)
            self.assertEqual(len(result["groups"]), 1)
        row = self.probe_one("windows-x64", "d3d12va", "encode_av1", b"",
                             "Driver does not support requested features. ValidationFlags: 0x10")
        self.assertEqual((row["status"], row["category"]), ("failed", "capability"))
        self.assertFalse(hardware.valid_classification(dict(row, reason="unexplained runtime failure"), {}))

    def test_hardware_encoder_rejects_silent_software_fallback(self):
        for backend, name, option, value in (("mf", "h264_mf", "-hw_encoding", "1"),
                                             ("videotoolbox", "h264_videotoolbox", "-allow_sw", "0")):
            run = Mock(side_effect=[b"", mp4(), pixels()])
            hardware.exercise(run, backend, "encode", name, {(320, 240): pixels()})
            command, inspect, decode = (call.args for call in run.call_args_list)
            self.assertTrue(run.call_args_list[1].kwargs["ffprobe"])
            self.assertEqual(inspect[-1], command[-1])
            self.assertEqual(decode[decode.index("-hwaccel") + 1], "none")
            self.assertEqual(command[command.index(option) + 1], value)
            self.assertIn(name, command)
            self.assertNotIn(name, decode)
        self.assertIn("qsv=ess:hw_any", hardware.device_args("qsv"))

    def test_linux_hardware_encoder_upload_and_software_readback(self):
        for backend in ("vaapi", "qsv"):
            run = Mock(side_effect=[b"", mp4(), pixels()])
            name = "h264_" + backend
            hardware.exercise(run, backend, "encode", name, {(320, 240): pixels()})
            encode, inspect, decode = (call.args for call in run.call_args_list)
            self.assertEqual(encode[encode.index("-filter_hw_device") + 1], "ess")
            self.assertTrue(encode[encode.index("-vf") + 1].startswith("format=nv12,hwupload"))
            self.assertEqual(encode[encode.index("-c:v") + 1], name)
            self.assertEqual(decode[decode.index("-i") + 1], encode[-1])
            self.assertEqual(decode[decode.index("-vf") + 1], "format=gray")
            self.assertNotIn("-init_hw_device", decode)
            self.assertNotIn(name, decode)

    def test_output_metrics_reject_empty_frames_or_wrong_content(self):
        raw = pixels()
        for invalid in (b"", raw[:-1], bytes(len(raw))):
            with self.assertRaises(ValueError):
                hardware.check_frames(invalid, raw)
        self.assertEqual(hardware.check_frames(raw, raw), 0)
        with self.assertRaisesRegex(ValueError, "AudioToolbox"):
            hardware.exercise(Mock(return_value=bytes(24000)), "audiotoolbox", "audio", "aac_at", {})

    @patch("scripts.hardware.subprocess.run")
    def test_corrupt_cpu_reference_prevents_hardware_success(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, b"")
        with self.assertRaisesRegex(ValueError, "software reference"):
            hardware.probe(self.ffmpeg, "linux-x64", features("linux-x64"), self.work)
