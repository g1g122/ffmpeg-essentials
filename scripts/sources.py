"""Prepare a single authenticated source tree for the complete build matrix."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import IncompleteRead
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
from urllib.error import URLError
from urllib.parse import urlsplit

if __package__:
    from . import license_audit, upstream
    from .plan import RUNNERS
else:
    import license_audit
    import upstream
    from plan import RUNNERS

ROOT = Path(__file__).resolve().parents[1]
FFMPEG_NOTICES = ["COPYING.GPLv3", "COPYING.GPLv2", "COPYING.LGPLv2.1", "COPYING.LGPLv3",
                  "LICENSE.md", "CREDITS"]
LICENSES = {
    "Apache-2.0 WITH LLVM-exception", "BSD-2-Clause", "BSD-3-Clause", "FTL",
    "GPL-2.0-or-later", "ISC", "LGPL-2.0-or-later", "LGPL-2.1-or-later", "MIT",
    "WTFPL", "ZPL-2.1", "Zlib",
}


def read(path):
    return json.loads(path.read_bytes())


def verify(path, expected):
    # The Linux build container uses Python 3.10, before hashlib.file_digest.
    hasher = hashlib.sha256()
    with path.open("rb") as src:
        while chunk := src.read(1024 * 1024):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    if digest != expected:
        raise ValueError(f"{path.name}: expected {expected}, received {digest} ({path.stat().st_size} bytes)")


def download_archive(dep, path):
    """Only promote an archive after checking the same pinned hash on every origin."""
    urls = [dep["url"], *dep.get("mirrors", [])]
    for index, url in enumerate(urls):
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            candidate = Path(tmp) / path.name
            try:
                upstream.download(url, candidate)
                verify(candidate, dep["sha256"])
            except (URLError, TimeoutError, ConnectionError, IncompleteRead, ValueError) as exc:
                message = f"{dep['name']} {dep['version']} from {url}: {exc}"
                if index + 1 == len(urls):
                    raise ValueError(message) from exc
                print(f"::warning title=Rejected source::{message}. Trying {urls[index + 1]}", flush=True)
                continue
            candidate.replace(path)
            return


def _platforms(dep):
    if "platform" not in dep:
        return []
    value = dep["platform"]
    return value if isinstance(value, list) else [value]


def lock():
    entries = read(ROOT / "config/dependencies.json")
    for field in ("name", "file"):
        if len({d[field] for d in entries}) != len(entries):
            raise ValueError(f"Duplicate dependency {field}")
    platforms = set(RUNNERS) | {target.partition("-")[0] for target in RUNNERS}
    for d in entries:
        selectors = _platforms(d)
        mirrors = d.get("mirrors", [])
        if not isinstance(mirrors, list) or (mirrors and d["name"] == "amf-headers"):
            raise ValueError(f"Invalid source mirrors for {d['name']}")
        urls = [d["url"], *mirrors]
        if not (re.fullmatch(r"[a-z0-9-]+", d["name"]) and d["version"]
                and re.fullmatch(r"[\w.-]+\.tar(?:\.(gz|xz))?", d["file"])
                and re.fullmatch(r"[a-f0-9]{64}", d["sha256"])
                and ("platform" not in d or selectors)
                and all(isinstance(s, str) and s in platforms for s in selectors)
                and len(set(selectors)) == len(selectors)
                and all(isinstance(url, str) and url.startswith("https://") and urlsplit(url).hostname
                        for url in urls) and len(set(urls)) == len(urls)
                and d["license"] in LICENSES and d["notices"]):
            raise ValueError(f"Unreviewed source or license: {d}")
        if d["name"] == "amf-headers" and not re.fullmatch(r"[a-f0-9]{64}", d.get("upstream_sha256", "")):
            raise ValueError("Missing upstream AMF checksum")
        for name in d["notices"]:
            if PurePosixPath(name).is_absolute() or ".." in name.split("/") or "\\" in name:
                raise ValueError(f"Invalid notice path: {name}")
    if {"ffmpeg", *(d["name"] for d in entries)} != license_audit.config("notice-rules.json").keys():
        raise ValueError("Dependency and license scope lists differ. Review added or removed components")
    return entries


def applies(dep, target):
    selectors = _platforms(dep)
    return "platform" not in dep or target in selectors or target.partition("-")[0] in selectors


def selected(targets):
    if not targets or not set(targets) <= RUNNERS.keys():
        raise ValueError(f"Invalid build targets: {targets}")
    return [dep for dep in lock() if any(applies(dep, target) for target in targets)]


def amf_headers(archive, dest):
    """The upstream SDK contains binaries. Keep just the MIT headers and license."""
    files = {}
    with tarfile.open(archive, "r|gz") as src:
        for member in src:
            name = member.name.partition("/")[2]
            if name == "LICENSE.txt" or re.fullmatch(r"amf/public/include/(core|components)/[\w.-]+\.h", name):
                if not member.isfile() or not 0 < member.size <= 4 * 1024 * 1024 or name in files:
                    raise ValueError(f"Invalid AMF header or notice: {name}")
                files[name] = src.extractfile(member).read()
    if not {"LICENSE.txt", "amf/public/include/core/Version.h"} <= files.keys():
        raise ValueError("Missing AMF version or license")
    # USTAR with normalized modes and timestamps keeps the SHA-256 independent of zlib.
    with tarfile.open(dest, "w:", format=tarfile.USTAR_FORMAT) as out:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(f"{dest.stem}/{name}")
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))


PROJECT_FILES = ("LICENSE", "NOTICE.md", "README.md", ".gitattributes", ".gitignore",
                 "config/dependencies.json", "config/profile.json", "config/samples.json",
                 "config/notice-rules.json", "config/license-review.json", "config/UNICODE-LICENSE.txt",
                 "config/FFMPEG-ATTRIBUTIONS.txt", "config/IJG-3-README.txt", "config/IJG-6a-README.txt",
                 "config/COPYING.RUNTIME", "config/ffmpeg-release.asc")
PROJECT_GLOBS = ("scripts/*.py", "scripts/*.sh", "tests/test_*.py", ".github/workflows/*.yml",
                 ".github/workflows/*.yaml", "docs/*.md")


def project_file(name):
    path = PurePosixPath("/" + name)
    return (name in PROJECT_FILES or any(path.match("/" + pattern) for pattern in PROJECT_GLOBS)
            or (name.startswith("patches/") and path.suffix in (".patch", ".diff")))


def snapshot(dest):
    # Never archive local media samples, credentials, logs, caches or the work tree wholesale.
    files = [ROOT / name for name in PROJECT_FILES]
    for pattern in (*PROJECT_GLOBS, "patches/**/*.patch", "patches/**/*.diff"):
        files.extend(ROOT.glob(pattern))
    for src in files:
        if src.is_symlink() or src.resolve() != src or not src.is_file():
            raise ValueError(f"Expected a regular project file: {src}")
        path = dest / src.relative_to(ROOT)
        path.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(src, path)


def collect_amf(dep, path, cache=None):
    """Cache only the verified, redistributable header archive, never the full SDK."""
    cached = cache / dep["file"] if cache else None
    if cached and cached.is_file() and not cached.is_symlink():
        verify(cached, dep["sha256"])
        shutil.copyfile(cached, path)
        verify(path, dep["sha256"])
        return
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        raw = Path(tmp) / "sdk.tar.gz"
        upstream.download(dep["url"], raw, limit=768 * 1024 * 1024)
        verify(raw, dep["upstream_sha256"])
        amf_headers(raw, path)
    verify(path, dep["sha256"])
    if cached:
        cache.mkdir(exist_ok=True, parents=True)
        with cached.open("xb") as dst, path.open("rb") as src:
            shutil.copyfileobj(src, dst)


def prepare(plan, out, offline=None, amf_cache=None):
    version = plan["version"]
    upstream.version_key(version)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError("Use an empty source output directory")
    archives, licenses = out / "archives", out / "licenses"
    archives.mkdir()
    entries = selected(plan["targets"])

    def collect(d):
        path = archives / d["file"]
        if offline:
            shutil.copyfile(offline / path.name, path)
            verify(path, d["sha256"])
        elif d["name"] == "amf-headers":
            collect_amf(d, path, amf_cache)
        else:
            download_archive(d, path)
        print(f"Verified {d['name']} {d['version']}", flush=True)

    if offline:
        for suffix in ("", ".asc"):
            name = f"ffmpeg-{version}.tar.xz{suffix}"
            shutil.copyfile(offline / name, archives / name)
        ffmpeg = upstream.verify_files(version, archives)
    else:
        ffmpeg = upstream.verify_download(version, archives)
    ffmpeg.update(license="GPL-3.0-or-later", notices=FFMPEG_NOTICES)
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(collect, entries))
    metadata = dict(ffmpeg=ffmpeg, dependencies=entries)
    index, materials = license_audit.collect(archives, metadata, plan["targets"])
    for name, data in materials.items():
        path = licenses / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    metadata["license_audit"] = index
    print(f"License audit {index['status']} ({len(index['components'])} components, "
          f"{len(materials)} files)", flush=True)
    if index["removed_components"]:
        print("::warning title=License review required::Removed components " + ", ".join(index["removed_components"]))
    if index["build_inputs"]["status"] == "review":
        print("::warning title=License review required::Build inputs changed. Check scope and runtimes.", flush=True)
    for name, record in index["components"].items():
        if record["status"] == "review":
            print(f"::warning title=License review required::{name} {record['reason']}", flush=True)
    (out / "project").mkdir()
    snapshot(out / "project")
    for filename, data in (("dependencies.json", metadata), ("release.json", plan)):
        (out / filename).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def unpack(source, target, work):
    info = read(source / "dependencies.json")
    plan = read(source / "release.json")
    ffmpeg = info["ffmpeg"]
    if (target not in plan["targets"] or info["dependencies"] != selected(plan["targets"])
            or plan["version"] != ffmpeg["version"]):
        raise ValueError("Build configuration differs from the staged sources")
    # CI authenticates the entire bundle by hash before this step. No GPG keyring
    # or network requests are needed on the individual build hosts.
    for d in [dict(ffmpeg, name="ffmpeg"), *info["dependencies"]]:
        if not applies(d, target) or d["name"] in ("mingw-w64", "llvm"):
            continue
        path, dest = source / "archives" / d["file"], work / d["name"]
        verify(path, d["sha256"])
        dest.mkdir(parents=True)
        subprocess.run(["tar", "-xf", str(path), "-C", str(dest), "--strip-components=1"], check=True)


def toolchain(dest):
    tool = read(ROOT / "config/profile.json")["llvm_mingw"]
    path = dest / "llvm-mingw.tar.xz"
    if not path.exists():
        upstream.download(tool["url"], path, limit=512 * 1024 * 1024)
    verify(path, tool["sha256"])
    subprocess.run(["tar", "-xf", str(path), "-C", str(dest), "--strip-components=1"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("prepare")
    stage.add_argument("--plan", type=Path, required=True)
    stage.add_argument("--out", type=Path, required=True)
    stage.add_argument("--offline", type=Path, help="use an existing archive directory")
    stage.add_argument("--amf-cache", type=Path, help="cache only the verified AMF header archive")
    expand = commands.add_parser("unpack")
    expand.add_argument("source", type=Path)
    expand.add_argument("target", choices=sorted(RUNNERS))
    expand.add_argument("work", type=Path)
    commands.add_parser("toolchain").add_argument("dest", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(read(args.plan), args.out, args.offline, args.amf_cache)
    elif args.command == "unpack":
        unpack(args.source, args.target, args.work)
    else:
        toolchain(args.dest)
