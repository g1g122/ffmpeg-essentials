"""Capture the inputs and tool versions used for each native or cross build."""

import json
import os
import platform
import subprocess
import sys
from pathlib import Path

if __package__:
    from .sources import applies
else:
    from sources import applies


def record(source, target, out, flags):
    release = json.loads((source / "release.json").read_bytes())
    tools = {"system": platform.platform(), "python": platform.python_version()}
    if target.startswith("linux-"):
        tools["userland"] = platform.freedesktop_os_release()["PRETTY_NAME"]
        tools["libc"] = os.confstr("CS_GNU_LIBC_VERSION")
    commands = [os.environ["CC"], os.environ["CXX"], "cmake", "meson", "ninja", "pkg-config"]
    if target.endswith("-x64"):
        commands.append("nasm")
    commands.extend(flag.split("=", 1)[1] for flag in flags if flag.startswith("--nvcc="))
    for command in commands:
        option = "-v" if command == "nasm" else "--version"
        tools[command] = subprocess.check_output([command, option], text=True).splitlines()[0]
    deps = json.loads((source / "dependencies.json").read_bytes())
    data = {key: release[key] for key in ("commit", "version", "tag")}
    data.update(target=target, configure=flags, tools=tools, x265_depths=[8, 10],
                ffmpeg_sha256=deps["ffmpeg"]["sha256"], dependencies={
        d["name"]: d["sha256"] for d in deps["dependencies"]
        if applies(d, target)})
    (out / "build.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    record(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), sys.argv[4:])
