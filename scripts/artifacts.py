"""Bind temporary Actions binaries to the source set uploaded by prepare."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time
from urllib.error import URLError
from urllib.request import Request, urlopen


def names(plan):
    attempt = plan.get("source_attempt")
    if any(type(n) is not int or n < 1 for n in (plan.get("run_id"), attempt)):
        raise ValueError("Missing or invalid source run or preparation attempt")
    return f"source-{attempt}", f"runtimes-{attempt}"


def instructions(plan):
    source, runtimes = names(plan)
    text = (f"{plan['tag']} | commit {plan['commit']} | run {plan['run_id']} | "
            f"source_attempt {plan['source_attempt']}\n")
    if len(plan["targets"]) == 1:
        text += ("Single-platform build for development, debugging and compatibility testing.\n"
                 "Full release validation across all six targets is pending.\n")
    return (text + "The same open source licenses apply as for official releases.\n"
            "FFmpeg and FFprobe: GPL-3.0-or-later. See the included licenses and notices.\n\n"
            "For native-* and tested-* artifacts, open this Actions run:\n"
            f"https://github.com/{plan['repository']}/actions/runs/{plan['run_id']}\n"
            f"Download {source} (source.tar) and {runtimes} (runtimes.tar).\n"
            "Unzip both, then extract both tar files into the same empty directory.\n"
            "Compare source/release.json and source/dependencies.json with the copies\n"
            "in this build. The tag alone does not identify a particular test build.\n")


def metadata(repo, artifact_id):
    if not artifact_id.isdecimal():
        raise ValueError("Invalid source artifact ID")
    request = Request(f"https://api.github.com/repos/{repo}/actions/artifacts/{artifact_id}",
                      headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=20) as response:
                return json.load(response)
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def retention(plan, artifacts, limit, now):
    # Leave more time than the entire compile job (5h) for staging and upload.
    days = limit
    for name, item in zip(names(plan), artifacts, strict=True):
        run = item.get("workflow_run") or {}
        if (item["name"] != name or item["expired"] or run.get("id") != plan["run_id"]
                or run.get("head_sha") != plan["commit"]):
            raise ValueError(f"Unavailable or mismatched source artifact: {name}")
        expires = datetime.fromisoformat(item["expires_at"])
        days = min(days, (expires - now - timedelta(hours=6)).days)
    if days < 1:
        raise ValueError("Source artifacts expire too soon to upload binaries. Re-run from prepare.")
    return days


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("native", "tested"))
    stage = parser.parse_args().stage
    plan = json.loads(Path("source/release.json").read_bytes())
    repo = os.environ["GITHUB_REPOSITORY"]
    if (plan["repository"] != repo or plan["run_id"] != int(os.environ["GITHUB_RUN_ID"])
            or plan["commit"] != os.environ["GITHUB_SHA"] or os.environ["TARGET"] not in plan["targets"]):
        raise ValueError("Source plan does not match this workflow run and target")
    items = [metadata(repo, os.environ[key]) for key in ("SOURCE_ID", "RUNTIMES_ID")]
    days = retention(plan, items, 3 if stage == "native" else 7, datetime.now(timezone.utc))
    if stage == "native":
        Path("SOURCE.txt").write_bytes(instructions(plan).encode())
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(f"days={days}", file=out)
    print(f"{stage} retention: {days} day(s), covered by {' and '.join(names(plan))}")


if __name__ == "__main__":
    main()
