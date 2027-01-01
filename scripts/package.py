"""Package tested executables and audit the release, including at publication time."""

import argparse
import hashlib
import json
import re
import shutil
import tarfile
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path, PurePosixPath

if __package__:
    from . import artifacts, elf, hardware, license_audit, linux_smoke, quality, sources, verify
else:
    import artifacts
    import elf
    import hardware
    import license_audit
    import linux_smoke
    import quality
    import sources
    import verify

TARGETS = {f"{os}-{arch}" for os in ("windows", "macos", "linux") for arch in ("x64", "arm64")}
REPORTS = ("build.json", "tests.json", "features.json")
REPORT_FILES = {*REPORTS, "verify.log", "config.h", "config_components.h", "config.mak", "libraries.txt"}
METADATA = ("release.json", "dependencies.json")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def files(root):
    result = {}
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink(), f"Unexpected symbolic link: {path}")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = path
    return result


def check_licenses(deps, hashes):
    for dep in license_audit.components(deps):
        for notice in dep["notices"]:
            require(dep["name"] + "/" + notice in hashes,
                    f"{dep['name']}: missing license, missing notice {notice}")
    license_audit.check_materials(deps.get("license_audit"), hashes)


def check_plan(plan):
    version, revision = plan["version"], plan["revision"]
    require(re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", version), "Invalid version")
    require(type(revision) is int and revision >= 1, "Invalid revision")
    require(plan["tag"] == f"v{version}-r{revision}", "Inconsistent tag")
    require(re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", plan["repository"]), "Invalid repository")
    targets = plan["targets"]
    require(len(targets) in (1, 6) and len(set(targets)) == len(targets) and
            set(targets) <= TARGETS, "Expected one target or all six targets")


def prefix(plan):
    return f"ffmpeg-{plan['tag'][1:]}"


def binary_name(plan, target):
    extension = ".zip" if target.startswith("windows-") else ".tar.xz"
    return f"{prefix(plan)}-{target}{extension}"


def url(plan, filename):
    return f"https://github.com/{plan['repository']}/releases/download/{plan['tag']}/{filename}"


def source_notice(plan):
    archive = f"{prefix(plan)}-source.tar.xz"
    complete = set(plan["targets"]) == TARGETS
    kind = "candidate" if complete else "preview"
    text = (artifacts.instructions(plan) +
            f"\nIn the {kind}-{plan['tag']} bundle, use the included {archive}.\n"
            "Check SHA256SUMS and match release.json to manifest.json.\n")
    if complete:
        text += ("\nFor a published release, use the permanent source archive only when\n"
                 "manifest.json matches this commit, run_id and source_attempt:\n"
                 f"{url(plan, archive)}\n")
    return text.encode()


def folder(archive):
    return archive.name.removesuffix(".tar.xz").removesuffix(".zip")


def pack(archive, entries):
    """Write normalized paths, executable modes and timestamps across all runners."""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as out:
            for name, path in sorted(entries.items()):
                info = zipfile.ZipInfo(f"{folder(archive)}/{name}")
                info.create_system = 3  # POSIX mode, independent of packaging host.
                info.external_attr = 0o100644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with path.open("rb") as src, out.open(info, "w") as dst:
                    shutil.copyfileobj(src, dst)
    else:
        # Source tarballs are already compressed.
        preset = 0 if archive.name.endswith("-source.tar.xz") else 3
        with tarfile.open(archive, "x:xz", preset=preset) as out:
            for name, path in sorted(entries.items()):
                info = tarfile.TarInfo(f"{folder(archive)}/{name}")
                info.mode = 0o755 if name.startswith("bin/") or name.endswith(".sh") else 0o644
                info.size = path.stat().st_size
                with path.open("rb") as src:
                    out.addfile(info, src)


def inspect(archive, documents=(), archives=None):
    """Hash members, optionally staging only flat, regular source archives for review."""
    hashes, metadata = {}, {}
    root = folder(archive) + "/"

    def add(name, stream):
        with closing(stream):
            key = name.removeprefix(root)
            path = PurePosixPath(key)
            require(name.startswith(root) and key not in hashes and path.as_posix() == key
                    and not path.is_absolute() and ".." not in path.parts and "\\" not in key,
                    f"{archive}: unexpected path {name}")
            if archives and key.startswith("archives/"):
                require(re.fullmatch(r"archives/[a-zA-Z0-9][\w.\-]*\.tar(?:\.(?:xz|gz))?(?:\.asc)?", key),
                        f"Unexpected source input {key}")
                dest = archives / path.name
                with dest.open("xb") as output:
                    shutil.copyfileobj(stream, output)
                hashes[key] = digest(dest)
            elif key in documents:
                data = stream.read(8 * 1024 * 1024)
                require(not stream.read(1), f"Oversize metadata: {key}")
                metadata[key] = json.loads(data)
                hashes[key] = hashlib.sha256(data).hexdigest()
            else:
                hashes[key] = hashlib.file_digest(stream, "sha256").hexdigest()

    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as src:
            for item in src.infolist():
                require(not item.is_dir() and item.external_attr >> 28 in (0, 8), item.filename)
                add(item.filename, src.open(item))
    else:
        with tarfile.open(archive, "r|xz") as src:
            for item in src:
                require(item.isfile() and (not item.name.startswith(root + "bin/") or item.mode & 0o111),
                        f"{archive}: invalid file or permissions: {item.name}")
                add(item.name, src.extractfile(item))
    require(set(documents) == metadata.keys(), f"{archive}: missing metadata")
    return hashes, metadata


def reports_for(plan, target, docs):
    build, tests, features = (docs[f"{target}/{name}"] for name in REPORTS)
    for report in (build, tests, features):
        require(report["target"] == target and report["version"] == plan["version"],
                f"{target}: target or version mismatch")
    require(build["tag"] == plan["tag"] and build["commit"] == plan["commit"]
            and build["configure"] and build["tools"], f"{target}: inconsistent build metadata")
    checks = tests["checks"]
    expected_checks = verify.checks_for(target)
    require(tests["status"] == "passed" and len(checks) == len(expected_checks)
            and {c.get("id") for c in checks} == expected_checks.keys()
            and all(c["status"] == "passed" for c in checks),
            f"{target}: tests incomplete or failed")
    verify.check_contract(features, target)
    verify.check_flags(build["configure"], target)
    cpu = features.get("cpu", {})
    require(cpu.get("runtime_cpudetect") is True and
            set(verify.CPU_FEATURES[target.split("-")[1]]).issubset(cpu.get("compiled", [])),
            f"{target}: missing CPU optimization or runtime detection evidence")
    if target.startswith("linux-"):
        arch = target.split("-")[1]
        for tool in ("ffmpeg", "ffprobe"):
            executable = features["binaries"][tool]
            elf.validate(executable.get("elf"), arch)
            require(executable.get("dependencies") == executable["elf"]["needed"],
                    f"{target}: inconsistent ELF dependencies for {tool}")
        for entry in checks:
            if entry["id"] in linux_smoke.CHECKS:
                linux_smoke.validate(entry["id"], arch, entry.get("metrics"))
    require(build["x265_depths"] == [8, 10], f"{target}: missing x265 multilib")
    extra = tests["optional"]
    devices = {f"hw.{b}.{a}": name for b, a, name in hardware.operations(target)}
    require(len(extra) == len(devices) + len(quality.LIMITS) and
            {r["id"] for r in extra} == devices.keys() | quality.LIMITS.keys(),
            f"{target}: optional coverage missing or duplicated")
    by_id = {r["id"]: r for r in extra if r["id"] in devices}
    for row in extra:
        key = row["id"]
        if key in devices:
            _, backend, action = key.split(".")
            require(row["scope"] == "hardware" and row["compiled"] is True and row["name"] == devices[key]
                    and row["status"] in ("passed", "failed", "skipped")
                    and row["runtime"] in ("ready", "unknown", "unavailable"),
                    f"{target}: invalid device information for {key}")
            if row["status"] == "passed":
                require(row["runtime"] == "ready" and row.get("stage") == "verify"
                        and row.get("category") == "passed"
                        and hardware.valid_metrics(action, row["name"], row.get("metrics")),
                        f"{target}: hardware success without evidence for {key}")
        else:
            require(row["scope"] == "coverage" and row["status"] == quality.LIMITS[key][0],
                    f"{target}: incorrect scope for {key}")
        require(row["status"] in quality.STATES and (row["status"] == "passed" or
                isinstance(row.get("reason"), str) and row["reason"].strip()),
                f"{target}: unexplained result for {key}")
        if key in devices and row["status"] == "skipped":
            stage = row.get("stage")
            require(row["runtime"] == "unavailable" and row.get("category") == "environment"
                    and stage in ("init", hardware.operation(action))
                    and hardware.unavailable(backend, stage, row["reason"]),
                    f"{target}: cannot skip {key} without evidence of an unavailable device, driver or runtime")
    for key, row in by_id.items():
        require(hardware.valid_classification(row, by_id), f"{target}: inconsistent hardware classification for {key}")
    totals = verify.report_totals(checks, extra)
    require(all(tests.get(k) == v for k, v in totals.items()), f"{target}: result totals mismatch")
    # Keep the exact diagnostic text in tests.json. The public manifest only needs affected operations.
    groups = [{k: group[k] for k in ("category", "stage", "ids")} for group in totals["hardware_summary"]["groups"]]
    suffix = ".exe" if target.startswith("windows-") else ""
    binaries = {f"bin/{tool}{suffix}": features["binaries"][tool]["sha256"]
                for tool in ("ffmpeg", "ffprobe")}
    # FFmpeg's -hwaccels lists device APIs but omits some encoder backends.
    interfaces = set(features["hwaccels"])
    for suffix, backend in (("_v4l2m2m", "v4l2m2m"), ("_mf", "mediafoundation"),
                            ("_videotoolbox", "videotoolbox")):
        if any(name.endswith(suffix) for name in features["encoders"]):
            interfaces.add(backend)
    interfaces.update(k.split(".")[1] for k in devices)
    return binaries, {"archive": binary_name(plan, target), "checks": len(checks),
                      "status": "passed", "hwaccels": sorted(interfaces), "counts": tests["counts"],
                      "hardware_summary": dict(counts=totals["hardware_summary"]["counts"], groups=groups),
                      "runtime_license": license_audit.runtime(target, build["tools"]),
                      "device_tests": {r["id"][3:]: r["status"] for r in extra if r["id"] in devices},
                      "device_categories": {r["id"][3:]: r["category"] for r in extra if r["id"] in devices}}


def binary(target, bin_dir, reports, source, out):
    plan = read(source / "release.json")
    check_plan(plan)
    require(target in plan["targets"], f"Unexpected target: {target}")
    report_files = files(reports)
    require(report_files.keys() == REPORT_FILES, f"{target}: unexpected or missing report files")
    docs = {f"{target}/{name}": read(reports / name) for name in REPORTS}
    binaries, result = reports_for(plan, target, docs)
    entries = {f"licenses/{name}": path for name, path in files(source / "licenses").items()}
    require(entries, "Missing licenses")
    check_licenses(read(source / "dependencies.json"), {n[9:]: digest(p) for n, p in entries.items()})
    entries.update({name: source / name for name in METADATA})
    entries.update({name: reports / name for name in REPORTS})
    for name, expected in binaries.items():
        path = bin_dir / Path(name).name
        require(digest(path) == expected, f"{target}: tested binary changed: {name}")
        entries[name] = path
    out.mkdir(exist_ok=True, parents=True)
    (out / target).mkdir()
    for name, path in report_files.items():
        shutil.copyfile(path, out / target / name)
    link = out / target / "SOURCE.txt"
    link.write_bytes(source_notice(plan))
    entries[link.name] = link
    pack(out / result["archive"], entries)


def check_sources(plan, deps, hashes, archives_dir):
    ffmpeg = deps["ffmpeg"]
    archives = {ffmpeg["file"], ffmpeg["file"] + ".asc", *(d["file"] for d in deps["dependencies"])}
    allowed = {*METADATA, *("archives/" + name for name in archives)}
    for name in hashes:
        if name in allowed or name.startswith("licenses/"):
            continue
        require(name.startswith("project/") and sources.project_file(name[8:]),
                f"Unexpected file in source archive: {name}")
    require(ffmpeg["version"] == plan["version"] and deps["dependencies"], "Source version or dependencies missing")
    require(hashes.get(f"archives/{ffmpeg['file']}.asc") == ffmpeg["signature_sha256"], "Signature mismatch")
    licenses = {key: sha for key, sha in hashes.items() if key.startswith("licenses/")}
    check_licenses(deps, {n[9:]: value for n, value in licenses.items()})
    require(hashlib.sha256(b"").hexdigest() not in licenses.values(), "Empty license file")
    require(len({name.casefold() for name in licenses}) == len(licenses), "License paths collide on Windows")
    for name, entry in [("ffmpeg", ffmpeg)] + [(d["name"], d) for d in deps["dependencies"]]:
        require(entry["license"] and hashes.get("archives/" + entry["file"]) == entry["sha256"],
                f"{name}: missing source, license or checksum mismatch")
        require(any(path.startswith(f"licenses/{name}/") for path in licenses), f"{name}: missing license")
    require(deps["dependencies"] == sources.selected(plan["targets"])
            and ffmpeg["notices"] == sources.FFMPEG_NOTICES
            and ffmpeg["license"] == "GPL-3.0-or-later", "License or dependency lock mismatch")
    for path in (*license_audit.FIXED.values(), *license_audit.BUILD_FILES, "config/dependencies.json",
                 "config/license-review.json", "config/notice-rules.json", "scripts/license_audit.py",
                 "scripts/sources.py", "scripts/package.py", "scripts/artifacts.py", "docs/licenses.md"):
        require(hashes.get("project/" + path) == digest(sources.ROOT / path),
                f"License input differs from build commit: {path}")
    # Re-extract from the actual archives. Two identically truncated copies and
    # a rewritten manifest must not be sufficient evidence at publication.
    regenerated, _ = license_audit.collect(archives_dir, deps, plan["targets"])
    require(regenerated == deps["license_audit"], "License evidence does not match archived source")
    for name in (*sources.PROJECT_FILES, "scripts/build.sh", "scripts/compile.sh", "scripts/bootstrap.py",
                 "scripts/package.py",
                 "scripts/verify.py", "scripts/sources.py", "scripts/samples.py", "scripts/photos.py",
                 "scripts/modern.py", "scripts/hardware.py", "scripts/quality.py", "scripts/record.py",
                 "scripts/elf.py", "scripts/linux_smoke.py"):
        require("project/" + name in hashes, f"Missing build project file: {name}")
    return licenses


def audit(directory, plan):
    """Derive the manifest from the actual assets. The publication gate forbids partial sets."""
    check_plan(plan)
    base = prefix(plan)
    complete = set(plan["targets"]) == TARGETS
    source_name = f"{base}-source.tar.xz"
    with tempfile.TemporaryDirectory() as tmp:
        archives = Path(tmp)
        source, metadata = inspect(directory / source_name, METADATA, archives)
        require(metadata["release.json"] == plan, "Source archive belongs to another build")
        deps = metadata["dependencies.json"]
        licenses = check_sources(plan, deps, source, archives)
    license_name = f"{base}-licenses.zip"
    require(inspect(directory / license_name)[0] == {n.removeprefix("licenses/"): h for n, h in licenses.items()},
            "Mismatched license archive")
    report_name = f"{base}-reports.tar.xz"
    reports, docs = inspect(directory / report_name, {f"{t}/{n}" for t in plan["targets"] for n in REPORTS})
    require(reports.keys() == {f"{t}/{n}" for t in plan["targets"] for n in REPORT_FILES | {"SOURCE.txt"}},
            "Unexpected or missing files in release reports")
    results = {}
    names = [license_name, report_name, source_name]
    for target in plan["targets"]:
        binaries, result = reports_for(plan, target, docs)
        components = {dep["name"]: dep["sha256"] for dep in deps["dependencies"]
                      if sources.applies(dep, target)}
        built = docs[f"{target}/build.json"]
        require(built["ffmpeg_sha256"] == deps["ffmpeg"]["sha256"]
                and built["dependencies"] == components,
                f"{target}: built dependency hashes differ from source bundle")
        results[target] = result
        expected = {**binaries, **licenses, **{n: source[n] for n in METADATA}}
        for name in (*REPORTS, "SOURCE.txt"):
            expected[name] = reports[f"{target}/{name}"]
        require(expected["SOURCE.txt"] == hashlib.sha256(source_notice(plan)).hexdigest(),
                f"{target}: incorrect source notice")
        filename = result["archive"]
        previous = plan.get("previous_sizes", {}).get(target)
        if previous is not None:
            size = (directory / filename).stat().st_size
            require(type(previous) is int and previous > 0, f"{target}: invalid previous size")
            require(size * 100 <= previous * 130,
                    f"{target}: archive size increased by over 30% ({previous} to {size} bytes)")
        require(inspect(directory / filename)[0] == expected, f"{target}: package differs from tested build")
        names.append(filename)
    assets = {}
    for name in names:
        path = directory / name
        assets[name] = {"sha256": digest(path), "bytes": path.stat().st_size,
                        "url": url(plan, name) if complete else name}
    return {**plan, "complete": complete, "assets": assets, "results": results,
            "sources": source_name, "dependencies": deps}


def hardware_failures(manifest):
    return {target: sorted(k for k, state in result["device_tests"].items() if state == "failed")
            for target, result in manifest["results"].items() if "failed" in result["device_tests"].values()}


def hardware_confirmation(manifest):
    """Bind a manual acknowledgment to the audited candidate, including its report hashes."""
    if not hardware_failures(manifest):
        return ""
    data = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return "HW-" + hashlib.sha256(data).hexdigest()[:16].upper()


def license_warnings(manifest):
    index = manifest["dependencies"]["license_audit"]
    warnings = [f"`{name}`　{row['reason']}" for name, row in index["components"].items()
                if row["status"] == "review"]
    if index["build_inputs"]["status"] == "review":
        warnings.append("请核对构建输入变化对授权范围和运行库的影响。")
    if index["removed_components"]:
        warnings.append("请核对移除的组件 " + ", ".join(index["removed_components"]))
    for target, result in manifest["results"].items():
        runtime = result["runtime_license"]
        if runtime["status"] == "review":
            warnings.append(f"`{target}` 的 {runtime['components']} 工具链记录需要核对。")
    return warnings


def build_summary(manifest):
    """Reviewer-only diagnostics and approval codes never enter the public release body."""
    lines = [review(manifest, actions=True), "## 构建审核", ""]
    warnings = license_warnings(manifest)
    if warnings:
        lines.extend(["**许可变化需复核**", ""] + ["- " + item for item in warnings])
    else:
        lines.append("许可检查通过。声明、对应源码、运行库记录和发行附件符合审核范围。")
    for target, result in manifest["results"].items():
        groups = result["hardware_summary"]["groups"]
        if not groups:
            continue
        lines.extend(["", f"### {target}", "", f"诊断与原始记录见 `{target}/tests.json`。", ""])
        for group in sorted(groups, key=lambda g: g["category"] != "output"):
            label = hardware.LABELS[group["category"]]
            ids = [f"`{key.removeprefix('hw.')}`" for key in group["ids"]]
            shared = f"同一次初始化影响 {len(ids)} 项，" if group["stage"] == "init" and len(ids) > 1 else ""
            lines.append(f"- **{label}**　{shared}{'、'.join(ids)}")
    if manifest["complete"] and (code := hardware_confirmation(manifest)):
        lines.extend(["", "## 硬件异常确认", "",
                      "核查详细报告后，如接受本次硬件异常，请在手动发布时将下列确认码填入 `hardware_review`。",
                      "", f"`{code}`"])
    return "\n".join(lines) + "\n"


def device_overview(result):
    """Show operation counts and identify shared causes without counting them as independent defects."""
    summary = result["hardware_summary"]
    counts = summary["counts"]
    if counts["passed"] == sum(counts.values()):
        return "全部通过"
    parts = []
    for category in ("output", "runtime", "parameters", "capability", "environment", "unverified"):
        affected = counts[category]
        if not affected:
            continue
        groups = [g for g in summary["groups"] if g["category"] == category]
        detail = f"{len(groups)} 组涉及 {affected} 项" if len(groups) < affected else f"{affected} 项"
        parts.append(f"{hardware.LABELS[category]} {detail}")
    return "，".join(parts)


def review(manifest, *, actions=False):
    version, tag, previous = (manifest[k] for k in ("version", "tag", "previous"))
    repo = "https://github.com/" + manifest["repository"]
    commit = manifest["commit"]
    change = {"initial": "首次发行", "feature": "上游功能更新", "maintenance": "上游维护更新",
              "revision": "发行包更新", "historical": "历史版本发行"}[manifest["change"]]
    results = manifest["results"]
    complete = manifest["complete"]
    release_links = complete and not actions
    lines = [f"# FFmpeg Essentials {tag}", "",
             f"FFmpeg {version} · 发行序号 r{manifest['revision']} · {change}" if complete else
             f"FFmpeg {version} · 单平台测试包，用于开发调试与兼容性验证。"
             "尚未完成六个目标的正式发行验收，适用与正式包相同的开源许可。", "",
             "仅提供 FFmpeg 和 FFprobe，静态集成核心与媒体库。支持 H.264、HEVC 8/10 位、AV1、VP9、"
             "AAC、Opus、HEIC/HEIF 读取、AVIF、字幕与 HDR 转 SDR。硬件加速按需使用。"]
    if manifest.get("notes"):
        lines.extend(["", manifest["notes"]])
    changes = manifest.get("dependency_changes", [])
    if changes:
        lines.extend(["", "**依赖变化**　" + "、".join(changes)])
    links = [f"[上游变更](https://github.com/FFmpeg/FFmpeg/blob/n{version}/Changelog)",
             f"[构建提交]({repo}/commit/{commit})"]
    if previous:
        links.append(f"[与 {previous} 比较]({repo}/compare/{previous}...{commit})")
    lines.extend(["", " · ".join(links), "", "## 下载与核心测试" if release_links else "## 核心测试", "",
                  "| 平台 | 文件 | 大小 | 核心通过 |", "| --- | --- | ---: | ---: |"])
    for target, result in results.items():
        name = result["archive"]
        asset = manifest["assets"][name]
        size = asset["bytes"]
        old = manifest.get("previous_sizes", {}).get(target)
        delta = f" ({size / old - 1:+.1%})" if old else ""
        download = f"[{name}]({asset['url']})" if release_links else f"`{name}`"
        passed = result["counts"]["core"]["passed"]
        lines.append(f"| {target} | {download} | {size / (1024 * 1024):.1f} MiB{delta} | {passed}/{result['checks']} |")
    lines.extend(["", f"[系统要求与硬件接口]({repo}/blob/{commit}/README.md#平台与硬件加速) · "
                  f"[公开测试素材]({repo}/blob/{commit}/docs/samples.md)", "",
                  "## 云端硬件验证", "",
                  "| 平台 | 实测通过 / 计划 | 其他结果 |", "| --- | ---: | --- |"])
    risks = []
    for target, result in results.items():
        counts = result["hardware_summary"]["counts"]
        lines.append(f"| {target} | {counts['passed']}/{sum(counts.values())} | {device_overview(result)} |")
        for group in result["hardware_summary"]["groups"]:
            if group["category"] == "output":
                risks.extend(f"`{target}/{key.removeprefix('hw.')}`" for key in group["ids"])
    lines.extend(["", "结果仅反映云端设备及驱动。同一初始化问题按组展示，受影响的操作均计入计划总数。"])
    if risks:
        lines.extend(["", "**输出异常，请勿覆盖原片。** 以下操作未通过输出验证，请核查报告后再使用。",
                      "", "、".join(risks)])
    if any(t.startswith("windows-") for t in results):
        lines.extend(["", "## 已知兼容性问题", "",
                      "**保留原片并回读输出。** 在 FFmpeg 9.1 的 Windows x64 双显卡笔记本实测中，Intel 组件通过 `av1_mf` "
                      "写入 MP4 时曾返回成功但文件损坏。可选 `libaom-av1` 或 `av1_nvenc`。", "",
                      "该机还出现 `scale_d3d11` 缩放失败、QSV 固定帧池分配失败和 NVIDIA D3D12 默认编码失败。"
                      "D3D12 H.264/HEVC 已验证 `-bf 0` 可用。"])
    lines.extend(["", f"[实机验证范围与替代方式]({repo}/blob/{commit}/docs/known-issues.md)"])
    base = prefix(manifest)
    files = [("完整对应源码", manifest["sources"]), ("第三方许可", base + "-licenses.zip"),
             ("详细测试报告", base + "-reports.tar.xz"), ("校验文件", "SHA256SUMS"), ("发行清单", "manifest.json")]
    if release_links:
        lines.extend(["", "## 发行材料", "",
                      f"正式发行下载见下方链接。使用 Actions 候选包时，请直接使用包内的 `{manifest['sources']}`。", "",
                      " · ".join(f"[{title}]({url(manifest, name)})" for title, name in files)])
    else:
        bundle = "candidate" if complete else "preview"
        source, runtimes = artifacts.names(manifest)
        lines.extend(["", "## 同次构建的对应源码", "",
                      f"`{bundle}-{tag}` 解压后包含以下文件。", "",
                      " · ".join(f"{title} `{name}`" for title, name in files), "",
                      f"`native-*` 和 `tested-*` 共用[同次运行]({repo}/actions/runs/{manifest['run_id']})"
                      f"的 `{source}` 和 `{runtimes}`。按 `SOURCE.txt` 将两个 tar 解包到同一目录。"])
    lines.extend(["", "FFmpeg 与 FFprobe 按 GPL-3.0-or-later 分发。请保留 `licenses/` 和 `SOURCE.txt`。"
                  f"[许可与再分发说明]({repo}/blob/{commit}/docs/licenses.md)",
                  "", "This software is based in part on the work of the Independent JPEG Group."])
    return "\n".join(lines) + "\n"


def checksums(directory, manifest):
    names = sorted([*manifest["assets"], "manifest.json", "RELEASE.md"])
    require(sorted(p.name for p in directory.iterdir() if p.name != "SHA256SUMS") == names,
            "Unexpected or missing release files")
    return "".join(f"{digest(directory / name)}  {name}\n" for name in names)


def assemble(inputs, source, out, summary=None):
    plan = read(source / "release.json")
    check_plan(plan)
    out.mkdir(parents=True, exist_ok=True)
    require(not list(out.iterdir()), "Release directory must be empty")
    reports = {}
    for target in plan["targets"]:
        name = binary_name(plan, target)
        shutil.copyfile(inputs / name, out / name)
        staged = files(inputs / target)
        require(staged.keys() == REPORT_FILES | {"SOURCE.txt"}, f"{target}: unexpected or missing report files")
        reports.update({f"{target}/{n}": p for n, p in staged.items()})
    base = prefix(plan)
    pack(out / f"{base}-reports.tar.xz", reports)
    pack(out / f"{base}-licenses.zip", files(source / "licenses"))
    pack(out / f"{base}-source.tar.xz", files(source))
    manifest = audit(out, plan)
    (out / "manifest.json").write_bytes((json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode())
    (out / "RELEASE.md").write_bytes(review(manifest).encode())
    (out / "SHA256SUMS").write_bytes(checksums(out, manifest).encode())
    if summary:
        with summary.open("a", encoding="utf-8") as stream:
            stream.write(build_summary(manifest))
    return manifest


def validate(directory: Path) -> dict:
    manifest = read(directory / "manifest.json")
    require(manifest["complete"] and set(manifest["targets"]) == TARGETS, "Cannot publish a partial build")
    plan = {k: v for k, v in manifest.items() if k not in ("complete", "assets", "results", "sources", "dependencies")}
    require(audit(directory, plan) == manifest, "Manifest differs from release contents")
    require((directory / "RELEASE.md").read_bytes() == review(manifest).encode(), "Review notes changed")
    require((directory / "SHA256SUMS").read_bytes() == checksums(directory, manifest).encode(), "Checksum mismatch")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    package = commands.add_parser("binary")
    package.add_argument("--target", required=True, choices=sorted(TARGETS))
    package.add_argument("--bin", dest="bin_dir", required=True, type=Path)
    package.add_argument("--reports", required=True, type=Path)
    release = commands.add_parser("assemble")
    release.add_argument("--inputs", required=True, type=Path)
    release.add_argument("--summary", type=Path, help="write review instructions to the Actions job summary")
    for command in (package, release):
        command.add_argument("--source", required=True, type=Path)
        command.add_argument("--out", required=True, type=Path)
    commands.add_parser("validate").add_argument("directory", type=Path)
    args = vars(parser.parse_args())
    {"binary": binary, "assemble": assemble, "validate": validate}[args.pop("command")](**args)
