"""Render local checks as a standalone, script-free report beside previews/."""

from html import escape
import json
import re

if __package__:
    from . import hardware, quality
else:
    import hardware
    import quality


GROUPS = {
    "comparison": "回归对比",
    "media": "媒体文件",
    "pair": "实况照片配对",
    "hardware": "硬件加速",
    "coverage": "测试覆盖范围",
    "review": "人工复核记录",
}
OPERATIONS = {
    "encode": "编码", "decode": "解码", "scale": "缩放", "audio": "音频编解码",
    "encode_av1": "AV1 编码（MP4）",
    "encode_pool64": "固定帧池编码（hwupload=extra_hw_frames=64）",
    "encode_h264": "H.264 编码（默认 B 帧设置）",
    "encode_hevc": "HEVC 编码（默认 B 帧设置）",
    "encode_h264_bf0": "H.264 编码对照（-bf 0）",
    "encode_hevc_bf0": "HEVC 编码对照（-bf 0）",
    "scale_upload": "软件解码后上传并缩放",
}
STAGES = {**OPERATIONS, "compile": "编译支持检查", "disabled": "未启用测试", "seed": "参考片生成",
          "init": "设备初始化", "verify": "输出验证"}
UNVERIFIED = {"build": "必要接口未编入，阻止发布", "verification": "校验过程出错", "disabled": "未启用测试"}
DEVICE_COLORS = {"passed": "passed", "environment": "skipped", "capability": "skipped",
                 "parameters": "manual", "runtime": "failed", "output": "failed", "unverified": "uncovered"}
RUNTIME = {"ready": "已初始化", "unavailable": "不可用", "unknown": "未确认"}
VIDEO_FIELDS = {"profile": "编码档次", "pix_fmt": "像素格式", "bit_depth": "位深",
                "sample_aspect_ratio": "像素宽高比", "color_range": "色彩范围"}
REASONS = {"not compiled": "构建未包含此功能",
           "device tests disabled for this run": "本次未启用设备测试"}
PRIORITY = ("failed", "manual", "uncovered", "skipped", "passed")
PREVIEW = re.compile(r"previews/[0-9]{6}(?:-motion)?\.png")
CLIP = re.compile(r"previews/[0-9]{6}(?:-motion)?\.(mp4|m4a)")
STYLE = """
* {box-sizing:border-box}
body {margin:0; background:#f5f7f9; color:#182b37; font:15px/1.6 system-ui,"Microsoft YaHei",sans-serif}
main {max-width:1160px; margin:auto; padding:42px 24px}
header {border-top:4px solid #116658; padding-top:22px}
header p {display:flex; flex-wrap:wrap; gap:.45rem 1.3rem; margin:0; color:#475b6a}
header strong {color:#116658}
h1 {font-size:clamp(26px,4vw,36px); margin:8px 0 12px}
section {margin-top:34px}
h2 {font-size:20px; margin:0 0 10px}
h2 small {font-size:14px; margin-left:.7em; font-weight:400}
p,pre,dl,figure {margin:0}
small,.muted {color:#526373}
.notice {margin-top:14px; color:#942b35; font-weight:600}
.counts {display:grid; grid-template-columns:repeat(auto-fit,minmax(134px,1fr)); gap:10px; margin:12px 0}
.counts div,figure,.table {background:white; border:1px solid #dce3e9; border-radius:10px}
.counts div {padding:10px 12px}
.summary th:not(:first-child),.summary td {text-align:right; font-variant-numeric:tabular-nums}
.summary th[scope=row] {border-top:1px solid #e4eaee; background:white}
.summary td {color:var(--fg); font-weight:600}
dd {font-size:28px; margin:0; line-height:1.4; font-weight:650; font-variant-numeric:tabular-nums}
.passed {--fg:#106353; --bg:#e3f4ed}
.failed {--fg:#a02633; --bg:#fce6e9}
.manual {--fg:#844b04; --bg:#fff0d4}
.skipped {--fg:#525f70; --bg:#edf1f5}
.uncovered {--fg:#3e5593; --bg:#e7efff}
dt,.badge {font-weight:600; font-size:13px; color:var(--fg); white-space:nowrap}
.badge {display:inline-block; padding:2px 9px; background:var(--bg); border-radius:6px}
.gallery {display:grid; grid-template-columns:repeat(auto-fill,minmax(min(100%,236px),1fr)); gap:14px; margin-top:14px}
figure {overflow:hidden}
a {display:block; background:#14212a}
a:focus-visible,summary:focus-visible {outline:3px solid #248976; outline-offset:-3px}
img {width:100%; height:180px; object-fit:contain; display:block}
video,audio {display:block; width:100%; min-width:215px; max-width:480px; max-height:320px; margin-top:10px}
figcaption {padding:10px 14px}
figcaption small {display:block}
.table {overflow-x:auto}
table {width:100%; min-width:650px; border-collapse:collapse; text-align:left; font-size:14px}
th,td {padding:13px 15px; vertical-align:top}
th {background:#ecf0f3; color:#475b6a; font-size:13px; white-space:nowrap}
td {border-top:1px solid #e4eaee}
td:first-child {width:25%}
.elapsed {text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums}
td code {display:block; font-size:12px; color:#526373}
td .reason {white-space:pre-wrap; max-height:11em; overflow:auto}
.changes {min-width:0; table-layout:fixed; margin-top:6px}
.changes th,.changes td {width:33.333%; padding:6px 9px; white-space:normal}
.changes th[scope=row] {border-top:1px solid #e4eaee; background:#f5f7f9}
.changes code {white-space:pre-wrap; max-height:14em; overflow:auto; color:#182b37}
body,td,pre {overflow-wrap:anywhere}
details {margin-top:4px}
summary {cursor:pointer; color:#116658}
pre {padding:10px; background:#f3f6f8; font-size:13px; white-space:pre-wrap; max-height:24em; overflow:auto}
@media(max-width:660px) {main {padding:20px 14px} .counts {grid-template-columns:repeat(2,1fr)}}
@media print {body {background:white} main {padding:0} .table {overflow:visible}
table {min-width:0; font-size:10pt} th,td {padding:6px} tr,figure {break-inside:avoid}
pre,td .reason,.changes code {overflow:visible; max-height:none}}
"""


def text(value):
    return escape(str(value).replace("\r\n", "\n").replace("\r", "\n"), quote=True)


def details(title, data):
    if not data:
        return ""
    body = json.dumps(data, ensure_ascii=False, indent=2)
    return f"<details><summary>{title}</summary><pre>{text(body)}</pre></details>"


def change_table(changes):
    lines = ['<table class="changes"><thead><tr><th scope="col">字段</th>'
             '<th scope="col">基线值</th><th scope="col">本次值</th></tr></thead><tbody>']
    for change in changes:
        lines.append(f'<tr><th scope="row"><code>{text(change["field"])}</code></th>')
        for key in ("before", "after"):
            if key in change:
                value = json.dumps(change[key], ensure_ascii=False, sort_keys=True)
                lines.append(f"<td><code>{text(value)}</code></td>")
            else:
                lines.append('<td class="muted">字段缺失</td>')
        lines.append("</tr>")
    return "".join(lines) + "</tbody></table>"


def observations(row, shared=None):
    actual = row.get("actual") or {}
    facts = [actual[key] for key in ("video_codec", "audio_codec", "transfer", "tone_map")
             if actual.get(key)]
    if actual.get("width") and actual.get("height"):
        facts.append(f'{actual["width"]} × {actual["height"]}')
    if actual.get("frames") is not None:
        facts.append(f'{actual["frames"]} 帧')
    if actual.get("rotation"):
        facts.append(f'旋转 {actual["rotation"]}°')
    for key, label in VIDEO_FIELDS.items():
        if actual.get(key) is not None:
            facts.append(f"{label} {actual[key]}")
    if actual.get("sample_rate"):
        facts.append(f'{actual["sample_rate"]} Hz')
    if actual.get("channels"):
        facts.append(f'{actual["channels"]} 声道')
    content = " · ".join(text(value) for value in facts)
    if row.get("encode_exit") == 0 and row.get("category") == "output":
        content += "<p>编码退出码为 0，输出未通过回读校验。</p>"
    if shared:
        content += f'<p class="muted">共用记录 {shared}</p>'
    elif row.get("reason"):
        reason = row["reason"]
        content += f'<p class="reason">{text(REASONS.get(reason, reason))}</p>'
    if row.get("scope") == "comparison" and row.get("changes"):
        content += change_table(row["changes"])
    content += details("测量指标", row.get("metrics"))
    content += details("媒体信息与元数据", actual)
    for resource in (actual, actual.get("motion", {})):
        src = resource.get("clip")
        if isinstance(src, str) and (match := CLIP.fullmatch(src)):
            tag = "video" if match[1] == "mp4" else "audio"
            content += f'<{tag} controls preload="none" src="{src}"></{tag}>'
    return content or "—"


def table(scope, rows, shared=None):
    devices = scope == "hardware"
    timed = scope != "comparison" or any(row.get("seconds") is not None for row in rows)
    headings = ["项目", "对比结果" if scope == "comparison" else "结果"]
    if devices:
        headings += ["编译支持", "设备状态"]
    headings.append("观测结果与说明")
    cells = "".join(f'<th scope="col">{label}</th>' for label in headings)
    if timed:
        cells += '<th scope="col" class="elapsed">耗时</th>'
    lines = [f'<div class="table"><table><thead><tr>{cells}</tr></thead><tbody>']
    for row in sorted(rows, key=lambda r: (r.get("category") != "output", PRIORITY.index(r["status"]))):
        name, key, state = row.get("name") or row["id"], row["id"], row["status"]
        label = text(name)
        if devices:
            action = key.rsplit(".", 1)[-1]
            operation = OPERATIONS.get(action)
            if key == "hw.d3d11va.scale":
                operation = "硬件解码后缩放"
            if key == "hw.qsv.encode":
                operation = "基础编码（未指定固定帧池）"
            if operation:
                label += " · " + operation
        if name != key:
            label += f"<code>{text(key)}</code>"
        category = row.get("category")
        result = (hardware.LABELS.get(category, hardware.LABELS["unverified"])
                  if devices else quality.STATES[state])
        badge = f'<span class="badge {state}">{result}</span>'
        if devices and category != "passed":
            explanation = UNVERIFIED.get(category)
            badge += f'<p class="muted">{quality.STATES[state]}'
            if explanation:
                badge += " · " + explanation
            badge += "</p>"
        lines.append(f"<tr><td>{label}</td><td>{badge}</td>")
        if devices:
            compiled = {True: "已编译", False: "未编译"}.get(row.get("compiled"), "未确认")
            runtime = row.get("runtime", "unknown")
            device = text(RUNTIME.get(runtime, runtime))
            adapter = row.get("adapter")
            if type(adapter) is int and adapter >= 0:
                device += f'<p>适配器 {adapter}</p>'
            if selected := row.get("device"):
                device += f'<p>{text(selected)}</p>'
            if control := row.get("passed_control"):
                device += f'<p>通过的对照项 {text(control)}</p>'
            if stage := row.get("stage"):
                device += f'<p class="muted">阶段 {text(STAGES.get(stage, stage))}</p>'
            lines.append(f"<td>{compiled}</td><td>{device}</td>")
        lines.append(f"<td>{observations(row, shared.get(key) if shared else None)}</td>")
        if timed:
            seconds = row.get("seconds")
            elapsed = "—" if seconds is None else f"{float(seconds):.3f} 秒"
            lines.append(f'<td class="elapsed">{elapsed}</td>')
        lines.append("</tr>")
    return "".join(lines) + "</tbody></table></div>"


def overview(counts):
    headings = "".join(f'<th scope="col">{label}</th>' for label in quality.STATES.values())
    parts = ['<section><h2>本地媒体与对比</h2><div class="table"><table class="summary">',
             f'<thead><tr><th scope="col">范围</th>{headings}</tr></thead><tbody>']
    for scope in ("media", "pair", "comparison", "coverage", "review"):
        if scope not in counts and scope != "media":
            continue
        parts.append(f'<tr><th scope="row">{GROUPS[scope]}</th>')
        for state in quality.STATES:
            value = int(counts.get(scope, {}).get(state, 0))
            parts.append(f'<td class="{state if value else "muted"}">{value}</td>')
        parts.append("</tr>")
    return "".join(parts) + "</tbody></table></div></section>"


def devices_section(rows, summary):
    parts = [f'<section><h2>硬件加速<small>{len(rows)} 项操作</small></h2>',
             '<p class="muted">按操作统计。编译支持、设备初始化与实际输出分别验证。</p>',
             '<dl class="counts">']
    for category, label in hardware.LABELS.items():
        count = int(summary["counts"][category])
        parts.append(f'<div class="{DEVICE_COLORS[category]}"><dt>{label}</dt><dd>{count}</dd></div>')
    parts.append("</dl>")
    shared = {}
    for i, group in enumerate((g for g in summary["groups"] if len(g["ids"]) > 1), 1):
        ids = group["ids"]
        shared.update(dict.fromkeys(ids, i))
        stage = text(STAGES.get(group["stage"], group["stage"]))
        if group["stage"] == "init":
            stage = text(hardware.device_type(ids[0].split(".")[1]).upper()) + " " + stage
        label = hardware.LABELS[group["category"]]
        parts.append(f'<details><summary>共用记录 {i} · {stage} · {label} · 影响 {len(ids)} 项操作</summary>'
                     f'<p>{text("、".join(ids))}</p><pre>{text(group["reason"])}</pre></details>')
    failed = any(row["status"] == "failed" for row in rows)
    if failed:
        parts.append('<p class="notice">请核对失败记录和测试条件。对照项通过仍保留原始失败。</p>')
    parts.append(f'<details{" open" if failed else ""}><summary>逐项结果与诊断</summary>')
    parts.append(table("hardware", rows, shared))
    return "".join(parts) + "</details></section>"


def gallery(rows):
    items = {}
    for row in rows:
        for key, label in (("preview", "画面预览"), ("motion_preview", "动态片段预览")):
            path = row.get(key)
            if not isinstance(path, str) or not PREVIEW.fullmatch(path):
                continue
            name = text(row.get("name") or row["id"])
            items.setdefault(path, f'<figure><a href="{path}" target="_blank" rel="noopener noreferrer">'
                             f'<img src="{path}" alt="{name} · {label}" loading="lazy"></a>'
                             f'<figcaption>{name}<small>{label}</small></figcaption></figure>')
    if not items:
        return ""
    return (
        '<section><h2>画面复核</h2><p class="muted">点击预览图可在新标签页放大。'
        '请对照原片检查方向、裁切、亮度与肤色。HDR 显示效果需在支持 HDR 的设备上另行确认。</p>'
        f'<details open><summary>共 {len(items)} 张预览图</summary>'
        f'<div class="gallery">{"".join(items.values())}</div></details></section>'
    )


def render(report: dict) -> str:
    rows = report["checks"]
    sections = {scope: [] for scope in GROUPS}
    for row in rows:
        sections[row["scope"]].append(row)
    parts = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        'img-src \'self\' file:; media-src \'self\' file:; style-src \'unsafe-inline\'; '
        'base-uri \'none\'; form-action \'none\'">',
        f'<title>本地媒体验证报告</title><style>{STYLE}</style></head><body><main>',
        '<header><p><strong>FFmpeg Essentials</strong>',
        f'<span>版本 {text(report["version"])}</span><span>{text(report["target"])}</span></p>',
        f'<h1>本地媒体验证报告</h1><p>共 {len(rows)} 项检查',
    ]
    if report.get("baseline"):
        parts.append(f'<span>对照基线 {text(report["baseline"])}</span>')
    parts.append("</p></header>")
    invalid = [r["id"] for r in sections["hardware"] if r["category"] == "output"]
    if invalid:
        parts.append(f'<p class="notice">输出异常 · {text("、".join(invalid))}。'
                     '文件可能损坏或内容不符。请保留原片，避免使用受影响的处理方式。</p>')
    context = {key: report[key] for key in ("project_build", "host", "options", "binaries") if key in report}
    parts.append(details("验证环境与构建记录", context))
    regressions = sum(row["status"] == "failed" for row in sections["comparison"])
    if regressions:
        parts.append(f'<p class="notice">有 {regressions} 项基线检查本次失败，请核对差异和测试环境。</p>')
    changed = sum(row["status"] == "manual" for row in sections["comparison"])
    if changed:
        parts.append(f'<p>另有 {changed} 项基线差异待人工复核。</p>' if regressions else
                     f'<p>有 {changed} 项基线差异待人工复核。</p>')
    parts.append(overview(report["counts"]))
    if sections["hardware"]:
        parts.append(devices_section(sections["hardware"], report["hardware_summary"]))
    for scope, title in GROUPS.items():
        if scope == "hardware":
            continue
        group = sections[scope]
        if group:
            parts.append(f'<section><h2>{title}<small>{len(group)} 项</small></h2>')
            if scope == "comparison" and changed:
                parts.append('<p class="muted">本次解码通过的文件也可能与基线有差异。请逐项核对变化。</p>')
            parts.append(table(scope, group) + "</section>")
        if scope == "comparison":
            parts.append(gallery(rows))
    return "".join(parts) + "</main></body></html>\n"
