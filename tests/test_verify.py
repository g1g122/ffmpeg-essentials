"""Regression tests for the native release gate, without a build toolchain."""

import contextlib
import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import verify


def features(target="linux-x64"):
    """Complete advertised interfaces for a simulated target with no attached devices."""
    values = {key: names.split() for key, names in verify.REQUIRED.items()}
    values.update(hwaccels=[], h264_devices=[])
    profile = json.loads((Path(__file__).resolve().parents[1] / "config/profile.json").read_bytes())
    flags = profile["flags"] + profile["platforms"][target.partition("-")[0]] + profile["targets"].get(target, [])
    if target.startswith("linux-"):
        for group in ("encoders", "decoders"):
            values[group].extend(["h264_v4l2m2m", "hevc_v4l2m2m"])
        values["hwaccels"].append("vaapi")
        values["h264_devices"].append("vaapi")
        values["encoders"].extend(["h264_vaapi", "hevc_vaapi"])
        values["filters"].extend(["hwupload", "hwdownload", "scale_vaapi"])
    elif target.startswith("macos-"):
        values["hwaccels"].append("videotoolbox")
        values["h264_devices"].append("videotoolbox")
        values["encoders"].extend(["h264_videotoolbox", "hevc_videotoolbox", "aac_at"])
        values["decoders"].append("aac_at")
        values["filters"].extend(["scale_vt", "hwdownload"])
    else:
        for group in ("hwaccels", "h264_devices"):
            values[group].extend(["dxva2", "d3d11va", "d3d12va"])
        values["encoders"].extend(["h264_mf", "hevc_mf", "av1_mf", "h264_d3d12va",
                                   "hevc_d3d12va", "av1_d3d12va"])
        values["filters"].extend(["scale_d3d11", "scale_d3d12", "hwupload", "hwdownload"])
        if target == "windows-x64":
            values["filters"].extend(["vpp_amf", "sr_amf"])
    if target == "windows-x64" or target.startswith("linux-"):
        flags.append("--nvcc=/usr/bin/clang-18" if target == "windows-x64" else "--nvcc=/usr/bin/clang-14")
        values["hwaccels"].append("cuda")
        values["h264_devices"].append("cuda")
        values["filters"].extend("scale_cuda thumbnail_cuda overlay_cuda transpose_cuda hwupload_cuda".split())
        backends = [("nvenc", "cuvid")]
        if target.endswith("-x64"):
            values["hwaccels"].append("qsv")
            values["filters"].extend(["scale_qsv", "vpp_qsv"])
            backends.append(("qsv", "qsv"))
        if target == "windows-x64":
            values["hwaccels"].append("amf")
            backends.append(("amf", "amf"))
        for codec in ("h264", "hevc", "av1"):
            for enc, dec in backends:
                values["encoders"].append(f"{codec}_{enc}")
                values["decoders"].append(f"{codec}_{dec}")
    return dict(values, configuration=" ".join(flags))


class RuntimeGate(unittest.TestCase):
    def test_xiph_decoders_must_both_produce_actual_audio(self):
        for target, codec in (("windows-arm64", "opus"), ("macos-arm64", "vorbis"), ("macos-x64", "vorbis")):
            with self.subTest(target=target):
                suite = verify.Suite(Path("bin"), target, "9.1", Path("reports"))
                probe = {"streams": [{"codec_type": "audio", "codec_name": codec}], "format": {}}
                with patch.object(suite, "run", return_value=json.dumps(probe).encode()), \
                        patch.object(suite, "ff", side_effect=[bytes(range(256)) * 375, bytes(96000)]) as decode, \
                        self.assertRaisesRegex(ValueError, "invalid audio from lib" + codec):
                    suite.probe("input", audio=codec)
                self.assertEqual([c.args[:3] for c in decode.call_args_list],
                                 [("-c:a", codec, "-i"), ("-c:a", "lib" + codec, "-i")])
                data = features(target)
                data["decoders"].remove("lib" + codec)
                with self.assertRaisesRegex(ValueError, "lib" + codec):
                    verify.check_contract(data, target)

    def test_feature_list_headers_flags_and_aliases(self):
        listing = """
 D.. = Demuxing supported
 .E. = Muxing supported
 ---
 D   mov,mp4,m4a,3gp,3g2,mj2 QuickTime / MOV
 D d lavfi Libavfilter virtual input device
  E  mp4 MPEG-4
 V....D libx264
 T.C overlay VV->V
 .. thumbnail V->V
Hardware acceleration methods:
videotoolbox
Input:
  file
Output:
  file
"""
        self.assertEqual(verify.features_from_listing(listing),
                         sorted("mov mp4 m4a 3gp 3g2 mj2 lavfi libx264 overlay thumbnail videotoolbox file".split()))

    def test_cpu_policy_checks_configure_and_nested_compiler_options(self):
        for target, flag in (
            ("windows-x64", "--cpu=haswell"),
            ("macos-x64", "--disable-x86asm"),
            ("linux-x64", "--disable-avx512"),
            ("linux-x64", "--extra-cflags=-O3 -march=native"),
            ("windows-x64", "--extra-cxxflags=-march=x86-64-v3"),
            ("windows-x64", "--cc=clang -mavx2"),
            ("linux-arm64", "--extra-cflags=-march=armv8-a+sve"),
            ("macos-arm64", "--extra-objcflags=-mcpu=apple-m1"),
            ("windows-arm64", "--disable-neon"),
        ):
            with self.subTest(target=target, flag=flag), self.assertRaisesRegex(ValueError, "invalid configuration"):
                verify.check_flags(features(target)["configuration"].split() + [flag], target)
        data = features("linux-x64")
        data["configuration"] += " '--extra-cflags=-O2 -mavx512f'"
        with self.assertRaisesRegex(ValueError, "mavx512f"):
            verify.check_contract(data, "linux-x64")

    def test_cpu_policy_checks_detected_features_and_inherited_flags(self):
        for target, macros, baseline in (
            ("linux-x64", "ARCH_X86_64 HAVE_X86ASM HAVE_SSE HAVE_SSE2 HAVE_AVX HAVE_AVX2 HAVE_AVX512", "x86-64"),
            ("macos-arm64", "ARCH_AARCH64 HAVE_NEON HAVE_SVE", "armv8-a"),
        ):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                reports = Path(tmp)
                header, make = reports / "config.h", reports / "config.mak"
                names = ["CONFIG_RUNTIME_CPUDETECT", *macros.split()]
                config = "".join(f"#define {name} 1\n" for name in names)
                flags = f"CFLAGS=-O2 -march={baseline} -mstack-alignment=16\n"
                make.write_text(flags + "NVCCFLAGS=--cuda-gpu-arch=sm_52\nfoo.o: CFLAGS += -mavx2\n")
                header.write_text(config)
                cpu = verify.check_cpu_build(reports, target)
                self.assertTrue(cpu["runtime_cpudetect"])
                self.assertIn("AVX2" if target.endswith("x64") else "SVE", cpu["compiled"])
                for name in names:
                    header.write_text(config.replace(f"{name} 1", f"{name} 0"))
                    with self.assertRaisesRegex(ValueError, name):
                        verify.check_cpu_build(reports, target)
                header.write_text(config)
                make.write_text(flags + "CXXFLAGS += -O3 -mcpu=native\n")
                with self.assertRaisesRegex(ValueError, "mcpu=native"):
                    verify.check_cpu_build(reports, target)

    def test_contract_rejects_regressions_and_nonfree(self):
        verify.check_contract(features(), "linux-x64")
        for flag in ("--enable-nonfree", "--enable-shared", "--disable-asm", "--cpu=native",
                     "--enable-libfdk-aac", "--enable-cuda-nvcc", "--enable-cuda-sdk", "--enable-libnpp",
                     "--disable-runtime-cpudetect", "--nvcc=nvcc", "--nvcc=/usr/local/cuda/bin/nvcc"):
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "invalid configuration"):
                data = features("windows-x64")
                data["configuration"] += " " + flag
                verify.check_contract(data, "windows-x64")
        for category in verify.REQUIRED:
            incomplete = features()
            incomplete[category].remove(verify.REQUIRED[category].split()[0])
            with self.subTest(category=category), self.assertRaisesRegex(ValueError, category):
                verify.check_contract(incomplete, "linux-x64")

    def test_platform_acceleration(self):
        for target, group, name in (
            ("linux-x64", "encoders", "h264_v4l2m2m"),
            ("linux-arm64", "decoders", "h264_v4l2m2m"),
            ("linux-x64", "hwaccels", "qsv"),
            ("linux-x64", "encoders", "hevc_qsv"),
            ("linux-x64", "decoders", "h264_qsv"),
            ("linux-x64", "filters", "scale_qsv"),
            ("linux-x64", "filters", "hwupload"),
            ("linux-x64", "filters", "hwdownload"),
            ("linux-x64", "encoders", "hevc_vaapi"),
            ("linux-x64", "h264_devices", "vaapi"),
            ("linux-arm64", "filters", "scale_vaapi"),
            ("linux-arm64", "filters", "scale_cuda"),
            ("linux-arm64", "encoders", "h264_nvenc"),
            ("linux-arm64", "decoders", "hevc_cuvid"),
            ("linux-arm64", "h264_devices", "cuda"),
            ("macos-arm64", "hwaccels", "videotoolbox"),
            ("macos-x64", "decoders", "aac_at"),
            ("windows-arm64", "hwaccels", "d3d12va"),
            ("windows-x64", "filters", "scale_cuda"),
            ("windows-x64", "encoders", "hevc_qsv"),
            ("windows-x64", "decoders", "h264_amf"),
            ("windows-x64", "h264_devices", "cuda"),
        ):
            with self.subTest(target=target, name=name):
                data = features(target)
                verify.check_contract(data, target)
                data[group].remove(name)
                with self.assertRaisesRegex(ValueError, name):
                    verify.check_contract(data, target)

    def test_windows_x64_requires_vendor_flags_and_native_aac(self):
        for flag in verify.hardware.WINDOWS_X64_FLAGS:
            data = features("windows-x64")
            data["configuration"] = data["configuration"].replace(flag, "")
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, flag):
                verify.check_contract(data, "windows-x64")
        data = features("windows-x64")
        data["encoders"].remove("aac")
        data["encoders"].append("libfdk_aac")
        with self.assertRaisesRegex(ValueError, "aac"):
            verify.check_contract(data, "windows-x64")

    def test_actual_nonfree_components_and_missing_compiler_are_rejected(self):
        for group, name in [("encoders", "libfdk_aac"), ("decoders", "libfdk_aac"), ("filters", "scale_npp")]:
            data = features("windows-x64")
            data[group].append(name)
            with self.assertRaisesRegex(ValueError, "nonfree"):
                verify.check_contract(data, "windows-x64")
        data = features("windows-x64")
        data["configuration"] = data["configuration"].replace("--nvcc=/usr/bin/clang-18", "")
        with self.assertRaisesRegex(ValueError, "compiler not recorded"):
            verify.check_contract(data, "windows-x64")

    def test_decode_capability_comes_from_h264_decoder(self):
        def listing(_, *args):
            if args == ("-hwaccels",):
                return b"Hardware acceleration methods:\ncuda\nqsv\nd3d11va\n"
            if args == ("-h", "decoder=h264"):
                return b"    Supported hardware devices: cuda d3d11va cuda\n    Supported pixel formats: nv12\n"
            return b""

        data = verify.listings(listing)
        self.assertEqual(data["h264_devices"], ["cuda", "d3d11va"])
        self.assertIn("qsv", data["hwaccels"])

    def test_windows_imports_and_target_architecture(self):
        data = bytearray(1024)
        struct.pack_into("<I", data, 60, 64)
        struct.pack_into("<4sHH12xH", data, 64, b"PE\0\0", 0xAA64, 1, 240)
        struct.pack_into("<H", data, 88, 0x20B)
        struct.pack_into("<III", data, 88 + 240 + 12, 4096, 512, 512)
        struct.pack_into("<II", data, 88 + 112 + 8, 4096, 40)
        struct.pack_into("<II", data, 88 + 112 + 13 * 8, 4096 + 40, 64)
        struct.pack_into("<I", data, 512 + 12, 4096 + 200)
        struct.pack_into("<I", data, 512 + 40 + 4, 4096 + 250)
        data[712:724] = b"KERNEL32.DLL"
        data[762:770] = b"x265.dll"
        self.assertEqual(verify.pe_imports(data, "arm64"), ["kernel32.dll", "x265.dll"])
        with self.assertRaisesRegex(ValueError, "architecture"):
            verify.pe_imports(data, "x64")
        verify.check_dlls(["kernel32.dll", "api-ms-win-crt-heap-l1-1-0.dll"])
        with self.assertRaisesRegex(ValueError, "x265.dll"):
            verify.check_dlls(verify.pe_imports(data, "arm64"))
        for name in ("nvcuda.dll", "nvencodeapi64.dll", "nvcuvid.dll", "amfrt64.dll", "libvpl.dll"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "unexpected DLL"):
                verify.check_dlls([name])

    def test_linux_required_flags_and_architecture_limits(self):
        for target in ("linux-x64", "linux-arm64"):
            data = features(target)
            required = list(verify.hardware.LINUX_FLAGS)
            if target == "linux-x64":
                required.append("--enable-libvpl")
            for flag in required:
                with self.subTest(target=target, flag=flag), self.assertRaisesRegex(ValueError, flag):
                    verify.check_flags(data["configuration"].replace(flag, "").split(), target)
        for target, flag in (("linux-arm64", "--enable-libvpl"), ("linux-x64", "--enable-amf"),
                             ("windows-x64", "--enable-vaapi"), ("macos-x64", "--enable-nvdec")):
            with self.subTest(target=target, flag=flag), self.assertRaisesRegex(ValueError, "unexpected"):
                verify.check_flags(features(target)["configuration"].split() + [flag], target)

    def test_linux_inspects_both_tools_before_execution(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            suite = verify.Suite(Path(tmp), "linux-arm64", "9.1", Path(tmp))
            for tool in suite.tools.values():
                tool.write_bytes(b"test")
            with patch("platform.system", return_value="Linux"), patch("platform.machine", return_value="aarch64"), \
                    patch.object(verify.elf, "inspect", side_effect=[{"needed": ["libc.so.6"]},
                                                                    ValueError("bad ELF")]) as inspect, \
                    patch.object(suite, "run") as run, self.assertRaisesRegex(ValueError, "bad ELF"):
                suite.inspect()
            self.assertEqual(inspect.call_count, 2)
            inspect.assert_called_with(suite.tools["ffprobe"], "arm64")
            self.assertEqual(suite.features["binaries"]["ffmpeg"]["dependencies"], ["libc.so.6"])
            run.assert_not_called()

    @patch("scripts.verify.subprocess.check_output")
    def test_macos_rejects_non_system_imports(self, command):
        system = "ffmpeg:\n\t/usr/lib/libSystem.B.dylib (compatibility version 1.0)\n"
        command.side_effect = ["arm64", " minos 13.0\n", system,
                               "arm64", " minos 13.0.0\n", system + "\t@rpath/libx265.dylib\n",
                               "arm64", " minos 13.1\n"]
        self.assertEqual(verify.dependencies(Path("ffmpeg"), "macos", "arm64"),
                         ["/usr/lib/libSystem.B.dylib"])
        with self.assertRaisesRegex(ValueError, "unexpected dylib"):
            verify.dependencies(Path("ffmpeg"), "macos", "arm64")
        with self.assertRaisesRegex(ValueError, "exceeds 13"):
            verify.dependencies(Path("ffmpeg"), "macos", "arm64")

    def test_missing_binary_records_failure(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            out = Path(tmp)
            suite = verify.Suite(out, "linux-x64", "9.1", out)
            with self.assertRaises((ValueError, FileNotFoundError)):
                suite.verify()
            report = json.loads((out / "tests.json").read_text())
            self.assertEqual(report["status"], "failed")
            self.assertIn("error", report["checks"][0])
            self.assertEqual(report["optional"][0]["status"], "uncovered")
            self.assertIsNone(report["optional"][0]["compiled"])
            self.assertEqual(report["counts"]["core"]["failed"], 1)
            self.assertEqual(report["hardware_summary"]["counts"]["passed"], 0)
            self.assertEqual(report["hardware_summary"]["counts"]["unverified"],
                             len([r for r in report["optional"] if r["scope"] == "hardware"]))
            self.assertIn("error", report)
            self.assertTrue((out / "features.json").exists())

    def test_missing_interface_is_reported_as_failure_even_if_suite_stops_early(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            out = Path(tmp)
            suite = verify.Suite(out, "windows-x64", "9.1", out)

            def contract():
                suite.features.update(features("windows-x64"))
                suite.features["filters"].remove("scale_cuda")
                with suite.check("features"):
                    verify.check_contract(suite.features, "windows-x64")

            with patch.object(suite, "inspect", side_effect=contract), self.assertRaisesRegex(ValueError, "scale_cuda"):
                suite.verify()
            data = json.loads((out / "tests.json").read_bytes())
            rows = {r["id"]: r for r in data["optional"]}
            self.assertEqual(data["status"], "failed")
            self.assertEqual(rows["hw.cuda.scale"]["stage"], "compile")
            self.assertEqual(rows["hw.cuda.scale"]["status"], "failed")
            self.assertFalse(rows["hw.cuda.scale"]["compiled"])
            self.assertEqual(rows["hw.qsv.encode"]["status"], "uncovered")

    def test_heic_item_offset_and_size(self):
        mp4 = b"\x00\x00\x00\x0cmdatdata\x00\x00\x00\x0bhvcCcfg"
        result = verify.heic_from_mp4(mp4)
        offset, size = struct.unpack_from(">II", result, result.index(b"iloc") + 18)
        self.assertEqual(result[offset:offset + size], b"data")
        self.assertIn(b"hvcCcfg", result)
