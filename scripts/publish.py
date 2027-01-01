"""Promote one manually approved, fully tested Actions build to a GitHub Release."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

if __package__:
    from . import package, plan
else:
    import package
    import plan


def require(condition, message):
    if not condition:
        raise ValueError(message)


def change(method, path, payload):
    return json.loads(subprocess.check_output(
        ["gh", "api", path, "--method", method, "--input", "-", "-H", "Content-Type: application/json"],
        input=json.dumps(payload).encode(),
    ))


def check_run(repo, branch, sha, run_id):
    project = plan.api(f"repos/{repo}")
    require(project["full_name"] == repo and project["visibility"] == "public",
            "Releases require a public source repository")
    require(project["default_branch"] == branch, "Publish from the default branch only")
    run = plan.api(f"repos/{repo}/actions/runs/{run_id}")
    workflow, _, ref = run["path"].partition("@")
    require(workflow == ".github/workflows/build.yml" and ref in ("", branch, f"refs/heads/{branch}", sha)
            and run["id"] == run_id and run["event"] in ("schedule", "workflow_dispatch")
            and run["repository"]["full_name"] == repo and run["head_repository"]["full_name"] == repo,
            "Not an official build run in this repository")
    require(run["status"] == "completed" and run["conclusion"] == "success",
            "The selected run did not complete successfully")
    require(run["head_branch"] == branch and run["head_sha"] == sha,
            "Build and publish must use the same default-branch commit")


def check_history(repo, tag, draft_id=None):
    """Reject collisions, including drafts and raw tags. Order only public stable releases."""
    tags = plan.api(f"repos/{repo}/tags?per_page=100", paginate=True)
    require(all(item["name"] != tag for item in tags), f"Tag {tag} already exists")
    releases = plan.api(f"repos/{repo}/releases?per_page=100", paginate=True)
    current = plan.TAG.fullmatch(tag)
    for item in releases:
        if item["tag_name"] == tag:
            require(draft_id is not None and item["id"] == draft_id and item["draft"],
                    f"Release or draft {tag} already exists")
    expected = plan.choose(current[1], releases, force=True)
    require(tag == expected["tag"], f"Expected next stable release {expected['tag']}, got {tag}")
    return "false" if expected["change"] == "historical" else "true"


def publish(run_id, tag, directory, hardware_review=""):
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("GITHUB_REF_TYPE") == "branch" and os.environ.get("GH_TOKEN"),
            "A manual workflow dispatch on a branch with GH_TOKEN is required")
    repo, branch, sha = (os.environ[k] for k in ("GITHUB_REPOSITORY", "GITHUB_REF_NAME", "GITHUB_SHA"))
    require(run_id > 0 and plan.TAG.fullmatch(tag), "Expected a build run ID and exact vX.Y[.Z]-rN tag")
    require(re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo)
            and re.fullmatch("[0-9a-f]{40}", sha), "Invalid GitHub repository or commit")
    check_run(repo, branch, sha, run_id)
    directory.mkdir(parents=True, exist_ok=True)
    require(not directory.is_symlink() and not any(directory.iterdir()), "Expected empty candidate directory")
    subprocess.run(["gh", "run", "download", str(run_id), "--repo", repo,
                    "--name", f"candidate-{tag}", "--dir", str(directory)], check=True)
    require(all(p.is_file() and not p.is_symlink() for p in directory.iterdir()),
            "Unexpected directory or symlink in candidate")
    manifest = package.validate(directory)
    require(type(manifest["run_id"]) is int and manifest["run_id"] == run_id and manifest["tag"] == tag
            and manifest["commit"] == sha and manifest["repository"] == repo,
            "Candidate does not match the approved run, tag, commit and repository")
    confirmation = package.hardware_confirmation(manifest)
    if confirmation:
        failures = ", ".join(f"{target}/{name}" for target, names in package.hardware_failures(manifest).items()
                             for name in names)
        require(hardware_review == confirmation,
                f"Hardware failures require separate confirmation: {failures}. "
                "Review tests.json and enter the hardware_review code from this build's Summary.")
        print(f"Hardware exceptions confirmed for build {run_id} ({tag}): {failures}")
    else:
        require(not hardware_review, "No hardware failures to approve. Leave hardware_review empty.")
    expected = {p.name: ("sha256:" + package.digest(p), p.stat().st_size) for p in directory.iterdir()}
    body = (directory / "RELEASE.md").read_text(encoding="utf-8")
    check_history(repo, tag)

    # First remote write. Bind all uploads to the new draft's numeric ID. Never
    # replace existing files or delete a failed draft automatically.
    base = f"repos/{repo}/releases"
    draft = change("POST", base, {"tag_name": tag, "target_commitish": sha, "draft": True,
                                  "name": f"FFmpeg Essentials {tag}", "body": body})
    draft_id = draft["id"]
    require(draft["draft"] and draft["tag_name"] == tag and type(draft_id) is int, "Invalid draft")
    endpoint = f"{base}/{draft_id}"
    print(f"Created draft {draft_id}. If upload fails, inspect the draft before retrying.", flush=True)
    for name in sorted(expected):
        url = f"https://uploads.github.com/{endpoint}/assets?name={quote(name)}"
        subprocess.run(["gh", "api", url, "--method", "POST", "-H", "Content-Type: application/octet-stream",
                        "--input", str(directory / name), "--silent"], check=True)

    # Recheck after the potentially long upload in case release history changed.
    latest = check_history(repo, tag, draft_id)
    stored = plan.api(endpoint)
    require(stored["draft"] and stored["tag_name"] == tag and stored["target_commitish"] == sha
            and stored["body"].splitlines() == body.splitlines(), "Draft metadata changed")
    assets = plan.api(f"{endpoint}/assets?per_page=100", paginate=True)
    uploaded = {a["name"]: (a["digest"], a["size"]) for a in assets if a["state"] == "uploaded"}
    require(len(assets) == len(expected) and uploaded == expected,
            "Draft assets, sizes or SHA-256 digests differ from the validated candidate")
    release = change("PATCH", endpoint, {"draft": False, "prerelease": False, "make_latest": latest})
    require(not release["draft"] and release["tag_name"] == tag, "Could not confirm release status")
    print(release["html_url"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=int, required=True, help="Actions build run ID from its URL")
    parser.add_argument("--tag", required=True, help="approved version, e.g. v9.1-r1")
    parser.add_argument("--dir", type=Path, required=True, help="empty download directory")
    parser.add_argument("--hardware-review", default="", help="candidate-specific hardware failure confirmation")
    args = parser.parse_args()
    publish(args.run, args.tag, args.dir, args.hardware_review)
