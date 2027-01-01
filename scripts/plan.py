"""Plan a candidate using only published stable releases for numbering."""

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

if __package__:
    from . import upstream
else:
    import upstream


ROOT = Path(__file__).resolve().parents[1]
RUNNERS = {
    "windows-x64": "windows-2025", "windows-arm64": "windows-11-arm",
    "macos-x64": "macos-15-intel", "macos-arm64": "macos-15",
    "linux-x64": "ubuntu-24.04", "linux-arm64": "ubuntu-24.04-arm",
}
TAG = re.compile(rf"v({upstream.VERSION})-r([1-9][0-9]*)")


def api(path, paginate=False):
    command = ["gh", "api", path]
    if paginate:
        command.extend(["--paginate", "--slurp"])
    response = json.loads(subprocess.check_output(command))
    return [item for page in response for item in page] if paginate else response


def choose(version, releases, force=False):
    key = upstream.version_key(version)
    stable = []
    revision = 1
    for item in releases:
        match = TAG.fullmatch(item["tag_name"])
        if not match or item["draft"] or item["prerelease"]:
            continue
        stable.append((upstream.version_key(match[1]), int(match[2]), item["tag_name"]))
        if match[1] == version:
            revision = max(revision, int(match[2]) + 1)
    previous, _, tag = max(stable, default=((), 0, ""))
    if not force and key <= previous:
        return None
    if not previous:
        change = "initial"
    elif key < previous:
        change = "historical"
    elif key == previous:
        change = "revision"
    elif key[:2] == previous[:2]:
        change = "maintenance"
    else:
        change = "feature"
    return dict(version=version, revision=revision, tag=f"v{version}-r{revision}",
                previous=tag, change=change)


def stable_builds(releases, previous):
    """Record published tags and commits for offline media comparisons, excluding reserved tags."""
    builds = {}
    for release in releases:
        tag = release["tag_name"]
        if not TAG.fullmatch(tag) or release["draft"] or release["prerelease"]:
            continue
        commit = release.get("target_commitish", "")
        if (re.fullmatch("[0-9a-f]{40}", commit) and
                any(a["name"] == "manifest.json" and a["state"] == "uploaded" for a in release.get("assets", []))):
            known = previous.get("stable_builds", {}).get(tag, {})
            builds[tag] = known if known.get("commit") == commit else {"commit": commit}
    if previous:
        if not previous.get("complete") or any(previous["results"][t]["status"] != "passed" for t in RUNNERS):
            raise ValueError("Previous stable release is incomplete or unverified")
        builds[previous["tag"]] = {"commit": previous["commit"], "run_id": previous["run_id"]}
    return builds


def compare(previous, dependencies):
    def platforms(dep):
        names = dep.get("platform", "全部平台")
        return "、".join(sorted(names)) if isinstance(names, list) else names

    if not previous:
        return [], {}
    old = {d["name"]: d for d in previous["dependencies"]["dependencies"]}
    new = {d["name"]: d for d in dependencies}
    changes = []
    for name in sorted(old.keys() | new.keys()):
        before, after = old.get(name, {}), new.get(name, {})
        if before.get("sha256") != after.get("sha256"):
            changes.append(f"{name} {before.get('version', '—')} → {after.get('version', '—')}")
        if before and after and platforms(before) != platforms(after):
            changes.append(f"{name} 适用平台 {platforms(before)} → {platforms(after)}")
    sizes = {t: previous["assets"][result["archive"]]["bytes"]
             for t, result in previous["results"].items()}
    return changes, sizes


def pending(repo, tag, commit):
    data = api(f"repos/{repo}/actions/artifacts?name=candidate-{tag}&per_page=100")
    for artifact in data["artifacts"]:
        run = artifact.get("workflow_run") or {}
        if artifact["expired"] or run.get("head_sha") != commit:
            continue
        info = api(f"repos/{repo}/actions/runs/{run['id']}")
        if (info["path"].partition("@")[0] == ".github/workflows/build.yml"
                and info["event"] in ("schedule", "workflow_dispatch")
                and info["conclusion"] == "success"):
            return True
    return False


def outputs(message, plan=None):
    print(message)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print(message, file=out)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(f"build={str(bool(plan)).lower()}", file=out)
        if plan:
            jobs = [dict(target=t, runner=RUNNERS[t],
                         compiler="ubuntu-24.04" if t.startswith("windows-") else RUNNERS[t])
                    for t in plan["targets"]]
            print("matrix=" + json.dumps({"include": jobs}), file=out)
            print("version=" + plan["version"], file=out)
            print("tag=" + plan["tag"], file=out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default="")
    parser.add_argument("--target", choices=["all", *RUNNERS], default="all")
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--notes", default="")
    args = parser.parse_args()
    version = args.version or upstream.latest()
    upstream.version_key(version)
    repo = os.environ["GITHUB_REPOSITORY"]
    commit = os.environ["GITHUB_SHA"]
    releases = api(f"repos/{repo}/releases?per_page=100", paginate=True)
    forced = bool(args.version) or args.rebuild or args.target != "all"
    plan = choose(version, releases, forced)
    if not plan:
        return outputs(f"FFmpeg {version} 已发布或低于当前版本，跳过自动构建。")
    if not forced and pending(repo, plan["tag"], commit):
        return outputs(f"{plan['tag']} 已通过测试并等待审核，无需重复构建。")
    previous = {}
    if plan["previous"]:
        url = f"https://github.com/{repo}/releases/download/{plan['previous']}/manifest.json"
        path = Path("previous.json")
        upstream.download(url, path, 4 * 1024 * 1024)
        previous = json.loads(path.read_bytes())
        if previous["tag"] != plan["previous"] or previous["repository"] != repo:
            raise ValueError("Previous release manifest does not match this repository")
    deps = json.loads((ROOT / "config/dependencies.json").read_bytes())
    changes, sizes = compare(previous, deps)
    plan.update(repository=repo, commit=commit, run_id=int(os.environ["GITHUB_RUN_ID"]),
                source_attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                stable_builds=stable_builds(releases, previous),
                targets=list(RUNNERS) if args.target == "all" else [args.target],
                notes=args.notes.strip(), dependency_changes=changes, previous_sizes=sizes)
    Path("plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    outputs(f"FFmpeg {version} · {plan['previous'] or '首次构建'} → {plan['tag']} · {args.target}", plan)


if __name__ == "__main__":
    main()
