"""The local report must never turn metadata or input paths into active content."""

import unittest
from html import unescape
from html.parser import HTMLParser

from scripts import hardware, local, quality, view


def html(*checks, **fields):
    report = dict(version="v9.1-r1", target="windows-x64", checks=checks, **local.summarize(checks))
    return view.render({**report, **fields})


class Elements(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.links, self.images, self.elements = [], [], set()
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.elements.add(tag)
        for key, value in attrs:
            if key == "href":
                self.links.append(value)
            if key == "src":
                self.images.append(value)


class LocalReport(unittest.TestCase):
    def test_empty_report_names_all_states(self):
        page = html()
        for label in quality.STATES.values():
            self.assertIn(label, page)
        self.assertIn("共 0 项检查", page)
        self.assertNotIn("发现 0 项回归", page)
        self.assertNotIn("<img", page)

    def test_manual_review_is_clickable_and_unique(self):
        paths = ["previews/000001.png", "previews/000001-motion.png"]
        row = dict(scope="media", status="passed", id="media.1", name="照片.jpg",
                   preview=paths[0], motion_preview=paths[1],
                   actual={"width": 320, "height": 180, "frames": 1, "tags": {"title": "照片标题"}})
        page = html(row, {**row, "scope": "review", "status": "manual"})
        elements = Elements(page)
        self.assertEqual(elements.links, paths)
        self.assertEqual(elements.images, paths)
        self.assertIn("320 × 180", page)
        self.assertIn("照片标题", page)
        self.assertIn("details", elements.elements)

    def test_windows_diagnostics_do_not_double_space(self):
        page = html(dict(scope="hardware", id="hw.d3d11va.scale", status="failed",
                         stage="scale", category="runtime", reason="failed\r\ntexture\rerror"))
        self.assertIn("failed\ntexture\nerror", page)
        self.assertNotIn("\r", page)

    def test_hardware_controls_keep_failures_visible(self):
        def check(key, name, category="passed", **fields):
            fields.setdefault("stage", "verify" if category == "passed" else "encode")
            if category != "passed":
                fields["reason"] = "operation failed"
            return dict(scope="hardware", id="hw." + key, name=name, compiled=True, runtime="ready",
                        status="passed" if category == "passed" else "failed", category=category, **fields)

        page = html(check("qsv.encode", "h264_qsv"),
                    check("qsv.encode_pool64", "h264_qsv", "parameters", stage="encode"),
                    check("d3d11va.decode", "d3d11"),
                    check("d3d11va.scale", "scale_d3d11", "runtime", stage="scale", adapter=0),
                    check("d3d11va.scale_upload", "scale_d3d11", adapter=1),
                    check("d3d12va.encode_h264", "h264_d3d12va", "parameters"),
                    check("d3d12va.encode_h264_bf0", "h264_d3d12va"),
                    check("d3d12va.encode_hevc", "hevc_d3d12va", "parameters"),
                    check("d3d12va.encode_hevc_bf0", "hevc_d3d12va"))
        self.assertEqual(page.count('class="badge failed"'), 4)
        self.assertEqual(page.count('class="badge passed"'), 5)
        for label in ("基础编码", "hwupload=extra_hw_frames=64", "d3d11 · 解码", "硬件解码后缩放",
                      "软件解码后上传并缩放", "适配器 0", "适配器 1", "阶段 缩放", "运行异常",
                      "参数兼容性问题", "对照项通过仍保留原始失败"):
            self.assertIn(label, page)
        for codec in ("H.264", "HEVC"):
            self.assertIn(codec + " 编码（默认 B 帧设置）", page)
            self.assertIn(codec + " 编码对照（-bf 0）", page)
        self.assertNotIn("损坏", page)
        for label in hardware.LABELS.values():
            self.assertIn(f"<dt>{label}</dt>", page)

    def test_shared_initialization_has_one_diagnostic_and_all_operations(self):
        rows = [dict(scope="hardware", id="hw." + key, status="skipped", compiled=True,
                     category="environment", stage="init", runtime="unavailable",
                     reason='Cannot load "nvcuda.dll" <script>')
                for key in ("nvenc.encode", "nvdec.decode", "cuda.scale")]
        page = html(*rows)
        self.assertIn("共用记录 1 · CUDA 设备初始化 · 环境不满足 · 影响 3 项操作", page)
        self.assertEqual(page.count("Cannot load &quot;nvcuda.dll&quot; &lt;script&gt;"), 1)
        self.assertIn("<dt>环境不满足</dt><dd>3</dd>", page)
        self.assertNotIn("script", Elements(page).elements)
        for row in rows:
            self.assertIn(row["id"], page)

    def test_invalid_output_and_failed_verification_are_distinct(self):
        row = dict(scope="hardware", id="hw.mf.encode_av1", name="av1_mf", status="failed",
                   compiled=True, runtime="ready", stage="verify", reason="verification failed")
        page = html(dict(row, category="output", encode_exit=0, reason="Empty sequence header"))
        for label in ("AV1 编码（MP4）", "已初始化", "阶段 输出验证", "输出异常 · hw.mf.encode_av1",
                      "Empty sequence header", "编码退出码为 0", "请保留原片"):
            self.assertIn(label, page)
        self.assertLess(page.index("请保留原片"), page.index("<h2>本地媒体与对比"))
        verification = html(dict(row, category="verification"))
        self.assertIn("<dt>未验证</dt><dd>1</dd>", verification)
        self.assertIn("校验过程出错", verification)
        self.assertNotIn("损坏", verification)

    def test_missing_hardware_and_missing_build_support_are_distinct(self):
        row = dict(scope="hardware", id="hw.mf.encode", name="h264_mf", status="skipped", compiled=True,
                   stage="encode", reason="no matching hardware MFT")
        skipped = html(dict(row, category="environment"),
                       dict(row, id="hw.qsv.encode", category="disabled", stage="disabled"))
        for label in ("环境不满足", "未启用测试"):
            self.assertIn(label, skipped)
        self.assertNotIn("原始失败", skipped)
        self.assertNotIn("阻止发布", skipped)
        build = html(dict(row, status="failed", compiled=False, stage="compile", category="build"))
        self.assertIn("必要接口未编入，阻止发布", build)

    def test_comparison_values_and_media_outcomes_are_separate(self):
        digest = "a3" * 32
        changes = [
            dict(field="motion.pix_fmt", before="yuv420p", after="yuv420p10le"),
            dict(field="motion.decoded_sha256", before=digest, after=None),
            dict(field="tags.title", after="null"),
            dict(field="tags.comment", before=""),
            dict(field="audio_streams", before=[{"default": False, "title": "原声"}], after=[True, 0]),
        ]
        page = html(dict(id="compare.1", scope="comparison", name="片段.mov", status="manual",
                         reason="请核对输出", changes=changes, metrics={"ratio": 1.1}),
                    dict(id="media.1", scope="media", name="片段.mov", status="passed",
                         actual=dict(pix_fmt="yuv420p10le", bit_depth=10, profile="Main 10",
                                     sample_aspect_ratio="1:1", color_range="tv")))
        comparison, media = unescape(page).split("<h2>媒体文件")
        self.assertIn('class="badge manual"', comparison)
        self.assertNotIn('class="badge failed"', comparison)
        self.assertNotIn("项回归", comparison)
        self.assertIn("本次解码通过的文件也可能与基线有差异", comparison)
        self.assertIn("请核对输出", comparison)
        self.assertIn("测量指标", comparison)
        self.assertLess(comparison.index("基线值"), comparison.index("本次值"))
        self.assertIn('motion.pix_fmt</code></th><td><code>"yuv420p"</code></td>'
                      '<td><code>"yuv420p10le"</code></td>', comparison)
        self.assertIn(f'<code>"{digest}"</code></td><td><code>null</code>', comparison)
        self.assertIn('字段缺失</td><td><code>"null"</code>', comparison)
        self.assertIn('<code>""</code></td><td class="muted">字段缺失', comparison)
        self.assertIn('[{"default": false, "title": "原声"}]', comparison)
        self.assertIn("[true, 0]", comparison)
        self.assertIn('class="badge passed"', media)
        self.assertNotIn('class="changes"', media)
        for label in ("像素格式 yuv420p10le", "位深 10", "编码档次 Main 10", "像素宽高比 1:1", "色彩范围 tv"):
            self.assertIn(label, media)

    def test_changes_and_stage_are_plain_text(self):
        payload = '</code><img src="//evil"><script>alert(1)</script>'
        page = html(dict(id="compare.1", scope="comparison", status="manual",
                         changes=[dict(field=payload, before={payload: [payload]}, after=payload)]),
                    dict(id="hw.test.encode", scope="hardware", status="failed", stage=payload,
                         category="runtime", reason=payload, adapter=payload))
        elements = Elements(page)
        self.assertFalse({"img", "script"} & elements.elements)
        self.assertEqual(page.count("&lt;script&gt;"), 6)
        self.assertNotIn("适配器", page)

    def test_escaping_and_local_png_allowlist(self):
        payload = '"><script>alert(1)</script><img src="//example.org" onerror="x">'
        bad = ["../outside.png", "previews/../../evil.png", "//remote/000001.png",
               "data:text/html,<svg>", "file:///tmp/private.png", "previews/123456.png\n",
               "previews/000001.svg", "previews/123456.png?x", "previews/１２３４５６.png",
               r"previews\000001.png", "previews/000001.png" + payload]
        checks = [dict(id=payload, name=payload, scope="media", status="failed",
                       reason=payload, preview=path, motion_preview=path,
                       actual={"tags": {payload: payload}, "video_codec": payload}) for path in bad]
        page = html(*checks, baseline=payload, target=payload, version=payload)
        elements = Elements(page)
        self.assertFalse(elements.links or elements.images)
        self.assertFalse({"script", "img", "svg", "iframe", "base", "link"} & elements.elements)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("Content-Security-Policy", page)

    def test_regressions_and_hardware_are_distinct(self):
        page = html(dict(id="compare.1", name="a.mov", scope="comparison", status="passed"),
                    dict(id="compare.2", name="b.mov", scope="comparison",
                         reason="输出尺寸变化", status="failed"),
                    dict(id="compare.3", name="c.mov", scope="comparison",
                         reason="解码耗时增加", status="manual"),
                    dict(id="hw.mf.encode", name="h264_mf", compiled=True, runtime="unavailable", stage="init",
                         scope="hardware", category="environment", reason="no device", status="skipped",
                         seconds=0.2, metrics={"frames": 5}),
                    dict(id="pair", name="片段", scope="pair", status="failed"),
                    *quality.limitations(), baseline="v9.0-r1")
        self.assertIn("有 1 项基线检查本次失败", page)
        self.assertIn("1 项基线差异待人工复核", page)
        self.assertIn("v9.0-r1", page)
        self.assertLess(page.index("b.mov"), page.index("a.mov"))
        for value in ("输出尺寸变化", "h264_mf", "编码", "已编译", "不可用", "阶段 设备初始化", "0.200 秒",
                      "测试覆盖范围", "实况照片配对", "测量指标"):
            self.assertIn(value, page)
