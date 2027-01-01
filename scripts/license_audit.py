"""Extract original notices and compare their contents and scope with the reviewed baseline."""

from collections import defaultdict
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

ROOT = Path(__file__).resolve().parents[1]
INDEX = "AUDIT.json"
SUPPLEMENT = "SOURCE-NOTICES.txt"
IJG = b"this software is based in part on the work of the Independent JPEG Group"
LEGAL_FILE = re.compile(r"^(?:licen[cs]es?|copying|patents?|notice[s]?|copyright|unlicense|"
                        r"third[-_]party[-_]notices|credits|authors|disclaimer)(?:[._-].*)?$", re.I)
CODE = re.compile(r"\.(?:[chm]|cc|cpp|cxx|cuh?|hxx|hh|hpp|mm|inc|inl|asm|s|sx|def|tcc|ipp|txx)(?:\.in)?$", re.I)
TOOLS = re.compile(r"(?:^|/)(?:tests?|testing|testdata|unittests|examples?|samples?|bench(?:mark)?s?|"
                   r"fuzz(?:er|ing)?|tools|checkasm|perf|docs?|demos?|googletest)/", re.I)
# C blocks (including later embedded notices), line comments and assembly headers.
COMMENT = re.compile(rb"/\*[\s\S]*?\*/|^[ \t]*(?://|;|@|#(?=[ \t]))[^\n]*", re.M)
LEGAL = re.compile(rb"copyright\b|\(c\)\s*\d{4}|\xc2\xa9|SPDX-License-Identifier|permission (?:is|to)|"
                   rb"all rights reserved|redistribution and use|public domain|without (?:any )?warranty|"
                   rb"(?:under|see|distributed|released|terms of|subject to|use of).{0,60}licen[cs]e|"
                   rb"the software is provided|based (?:in part )?on|derived from|copied from", re.I)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return (json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def config(name):
    return json.loads((ROOT / "config" / name).read_bytes())


def missing(detail):
    raise ValueError(f"License audit [missing] {detail}")


def blocks(data):
    """Keep adjacent paragraphs together, including attributions preceding the grant."""
    start = end = None
    for match in COMMENT.finditer(data):
        if start is not None and data[end:match.start()].strip():
            if LEGAL.search(data[start:end]):
                yield start, data[start:end]
            start = None
        if start is None:
            start = match.start()
        end = match.end()
    if start is not None and LEGAL.search(data[start:end]):
        yield start, data[start:end]


def supplement(groups):
    result = [b"Source notices. Each source path and starting line precedes the verbatim text.\n"]
    for block in sorted(groups, key=lambda b: min(groups[b])):
        result.extend([b"\n", ("\n".join(sorted(groups[block])) + "\n").encode(), block, b"\n"])
    return b"".join(result)


def scan(archive, component, dep, rule):
    """Return relative paths and original bytes, plus coverage information."""
    include = re.compile(rule["include"])
    exclude = re.compile(rule.get("exclude", r"(?!)"))
    remaining = dict(rule.get("required", {}))
    explicit = set(dep["notices"])
    groups, files, evidence = defaultdict(list), {}, {}
    scanned, ignored, seen = 0, 0, set()
    discoveries = []
    with tarfile.open(archive, "r|*") as tar:
        for member in tar:
            tar.members.clear()  # LLVM has many unrelated compiler/test files.
            path = member.name.partition("/")[2]
            short = path.rsplit("/", 1)[-1]
            if not path or member.isdir():
                continue
            # credits.c for example is code and may include embedded grant strings.
            doc = bool(LEGAL_FILE.fullmatch(short) and not CODE.search(short))
            listed = path in explicit
            if not listed:
                if TOOLS.search(path) or exclude.search(path) or not (include.match(path) or (doc and "/" not in path)):
                    ignored += int(doc)
                    continue
                if not (doc or CODE.search(path) or path in remaining or
                        (component == "llvm" and path.startswith("libcxx/include/") and "." not in short)):
                    continue
            if not member.isfile():
                if listed or path in remaining:
                    missing(f"{component}/{path} is not a regular file")
                continue
            key = PurePosixPath(path)
            if (key.is_absolute() or key.as_posix() != path or ".." in key.parts or
                    re.search(r"[:\\\x00-\x1f]", path) or path in seen):
                missing(f"unsafe or duplicate source path {component}/{path}")
            seen.add(path)
            if member.size > 8 * 1024 * 1024:
                missing(f"oversized input requires review: {component}/{path}")
            data = tar.extractfile(member).read()
            if (doc or listed) and not data.strip():
                missing(f"empty notice {component}/{path}")
            if listed:
                files[path] = data
            if doc and not listed:
                discoveries.append(path)
            if doc or listed:
                notices = [(0, data)]
            else:
                scanned += 1
                notices = list(blocks(data))
                if path in rule.get("strings", {}):
                    first, last = (marker.encode() for marker in rule["strings"][path])
                    start = data.find(first)
                    end = data.find(last, start)
                    if start < 0 or end < 0:
                        missing(f"missing embedded credit {component}/{path}")
                    notices.append((start, data[start:end + len(last)]))
            if path in remaining:
                present = b"\n".join(b for _, b in notices).lower()
                for text in remaining.pop(path):
                    if text.lower().encode() not in present:
                        missing(f"{component}/{path} lacks required text {text!r}")
            if notices:
                evidence[path] = [sha(block) for _, block in notices]
                if not listed:
                    for offset, block in notices:
                        line = data.count(b"\n", 0, offset) + 1
                        groups[block].append(f"{path}:{line}")
    absent = sorted((explicit - files.keys()) | remaining.keys() | (rule.get("strings", {}).keys() - evidence.keys()))
    if absent:
        missing(f"{component}: missing notice {', '.join(absent)}")
    if groups:
        files[SUPPLEMENT] = supplement(groups)
    return files, dict(scanned=scanned, notice_sources=len(evidence), blocks=len(groups),
                       discovered=sorted(discoveries), excluded_documents=ignored,
                       inventory_sha256=sha(encode(evidence)))

# These are part of the distribution but not separate codec archives.
FIXED = {
    "project/LICENSE": "LICENSE",
    "NOTICE.md": "NOTICE.md",
    "unicode/LICENSE.txt": "config/UNICODE-LICENSE.txt",
    "ffmpeg/ATTRIBUTIONS.txt": "config/FFMPEG-ATTRIBUTIONS.txt",
    "ffmpeg/ijg/3/README": "config/IJG-3-README.txt",
    "ffmpeg/ijg/6a/README": "config/IJG-6a-README.txt",
    "gcc/COPYING.RUNTIME": "config/COPYING.RUNTIME",
}


def fixed_materials(targets):
    return {name: (ROOT / source).read_bytes() for name, source in FIXED.items()
            if not name.startswith("gcc/") or any(t.startswith("linux-") for t in targets)}


def fingerprints(files):
    return {name: sha(data) for name, data in files.items()}


def components(deps):
    return [dict(deps["ffmpeg"], name="ffmpeg"), *deps["dependencies"]]


BUILD_FILES = ("scripts/build.sh", "scripts/compile.sh", "config/profile.json")


def build_inputs():
    """Detect changes to selected features, runtime linkage or pinned toolchain."""
    inputs = {name: sha((ROOT / name).read_bytes()) for name in BUILD_FILES if name.endswith(".sh")}
    return sha(encode(dict(scripts=inputs, profile=config("profile.json"))))


def component_pin(dep, rule, originals, inventory):
    # The inventory binds source paths to verbatim notice blocks. Line numbers
    # in the generated supplement are locators, not part of a grant.
    material = dict(license=dep["license"], platform=dep.get("platform", "all"),
                    scope={key: value for key, value in rule.items() if key != "scope"},
                    documents=sorted(dep["notices"]), inventory=inventory["inventory_sha256"])
    return dict(version=dep["version"], archive=dep["sha256"], contents=sha(encode(material)),
                files=sha(encode(fingerprints(originals))))


def collect(archives, deps, targets, baseline=None):
    """Regenerate licenses and index, including during independent release validation."""
    rules = config("notice-rules.json")
    if baseline is None:
        baseline = config("license-review.json")
        if not all(baseline.get(k) for k in ("components", "fixed", "build_inputs", "tools")):
            missing("incomplete license review baseline")
        if baseline["fixed"].keys() != FIXED.keys():
            missing("reviewed fixed notice list changed")
    inputs = build_inputs()
    changed = inputs != baseline.get("build_inputs")
    files = fixed_materials(targets)
    if IJG.lower() not in files["NOTICE.md"].lower():
        missing("IJG acknowledgment in NOTICE.md")
    for name, data in files.items():
        if not data.strip() or (baseline and baseline["fixed"].get(name) != sha(data)):
            missing(f"changed or missing reviewed notice {name}")
    entries = {}
    for dep in components(deps):
        name = dep["name"]
        rule = rules.get(name)
        if not rule or name in entries:
            missing(f"unclassified or duplicate component {name}")
        with (archives / dep["file"]).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != dep["sha256"]:
                missing(f"{name} archive checksum mismatch")
        originals, inventory = scan(archives / dep["file"], name, dep, rule)
        pin = component_pin(dep, rule, originals, inventory)
        prior = baseline.get("components", {}).get(name)
        # Identical source bytes must reproduce the complete set of reviewed files.
        if prior and prior["archive"] == pin["archive"] and prior["files"] != pin["files"]:
            missing(f"{name} notice coverage differs for the same archive. Recheck paths, grants and credits")
        status = "passed" if prior and prior["contents"] == pin["contents"] else "review"
        selectors = dep.get("platform", [])
        if isinstance(selectors, str):
            selectors = [selectors]
        active = sorted(t for t in targets if not selectors or t in selectors or t.split("-")[0] in selectors)
        if not active:
            missing(f"unexpected component for targets: {name}")
        entries[name] = dict(status=status, targets=active, license=dep["license"], scope=rule["scope"],
                             fingerprint=pin, **inventory)
        if status == "review":
            entries[name]["reason"] = ("许可材料、声明路径或适用范围发生变化。" if prior
                                       else "新增组件，尚无许可审核基线。")
            entries[name]["previous"] = prior
        files.update({f"{name}/{path}": data for path, data in originals.items()})
    removed = sorted(baseline.get("components", {}).keys() - rules.keys())
    review = changed or removed or any(d["status"] == "review" for d in entries.values())
    index = dict(schema=1, status="review" if review else "passed",
                 removed_components=removed,
                 build_inputs=dict(status="review" if changed else "passed", sha256=inputs),
                 components=entries, files=fingerprints(files),
                 not_applicable=sorted(set(rules) - set(entries)),
                 excluded="Build-only tools, test and example trees, host system libraries and vendor drivers.")
    files[INDEX] = encode(index)
    return index, files


def check_materials(index, hashes):
    """Native jobs receive licenses and metadata, but no upstream archives."""
    if not index or index.get("schema") != 1 or index.get("status") not in ("passed", "review"):
        missing("absent or invalid license audit")
    expected = {**index["files"], INDEX: sha(encode(index))}
    extra = hashes.keys() - expected.keys()
    if extra:
        missing(f"Unexpected files in license materials: {sorted(extra)}")
    for path, digest in expected.items():
        if hashes.get(path) != digest:
            missing(f"missing license or changed content: {path}")


def tool_series(value):
    """Ignore package and patch revisions only for recognized compiler families."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"((?:gcc|g\+\+)-\d+) \(Ubuntu (\d+\.\d+)\.\d+-[\w.+~-]+\) \2\.\d+", value)
    if match:
        return match.groups()
    match = re.fullmatch(r"(clang) version (\d+\.\d+)\.\d+"
                         r" \(https://github\.com/llvm/llvm-project\.git [a-f0-9]{40}\)", value)
    return match.groups() if match else None


def runtime(target, tools):
    """Compare the build record, not the machine running this validation."""
    if target.startswith("macos-"):
        return dict(status="not_applicable", components="system frameworks and libc++")
    if target.startswith("windows-"):
        prefix = "aarch64" if target.endswith("arm64") else "x86_64"
        keys = [prefix + "-w64-mingw32-clang" + suffix for suffix in ("", "++")]
        components = "MinGW-w64 / LLVM runtimes"
    else:
        keys = ["gcc-12", "g++-12"]
        components = "libgcc / libstdc++ with GCC Runtime Library Exception 3.1"
    observed = {key: tools.get(key) for key in keys}
    reviewed = config("license-review.json")["tools"]
    ok = all((series := tool_series(value)) and series == tool_series(reviewed.get(key))
             for key, value in observed.items())
    return dict(status="passed" if ok else "review", components=components, tools=observed)


def propose(archives, version, out):
    """Prepare an offline comparison only. Never update the trusted baseline."""
    if __package__:
        from . import sources
    else:
        import sources
    if not out.resolve().is_relative_to((ROOT / ".work").resolve()) or out.exists():
        raise ValueError("Choose a new output directory under .work")
    ffmpeg = sources.upstream.verify_files(version, archives)
    ffmpeg.update(license="GPL-3.0-or-later", notices=sources.FFMPEG_NOTICES)
    deps = dict(ffmpeg=ffmpeg, dependencies=sources.lock())
    targets = sorted(sources.RUNNERS)
    index, materials = collect(archives, deps, targets, baseline={})
    current = config("license-review.json")
    proposal = dict(components={k: r["fingerprint"] for k, r in index["components"].items()},
                    fixed=fingerprints(fixed_materials(targets)), build_inputs=build_inputs(),
                    tools=current["tools"])  # Tool versions require independent build records.
    out.mkdir(parents=True)
    (out / "proposed.json").write_bytes(encode(proposal))
    for name, data in materials.items():
        if name == INDEX:
            continue  # This pass constructs a proposal without applying the reviewed baseline.
        dest = out / "evidence" / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(data)
    changed = False
    for section in ("components", "fixed"):
        old, new = current[section], proposal[section]
        for key in sorted(old.keys() | new.keys()):
            if section == "components" and key in old and key in new and old[key]["contents"] == new[key]["contents"]:
                continue
            if old.get(key) != new.get(key):
                changed = True
                state = "added" if key not in old else "removed" if key not in new else "changed"
                print(section, state, key)
    if current["build_inputs"] != proposal["build_inputs"]:
        changed = True
        print("Build inputs changed. Recheck code and runtime scope.")
    if not changed:
        print("License comparison passed.")
    print("Comparison saved. The reviewed baseline was not modified.")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=propose.__doc__)
    parser.add_argument("archives", type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    propose(args.archives, args.version, args.out)

