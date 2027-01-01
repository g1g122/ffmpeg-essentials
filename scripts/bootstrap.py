"""Reuse runner tools, isolating missing CMake, Meson and Ninja from the system package manager."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


# Binary wheels for macOS universal2, Linux x86_64 and Linux aarch64. Windows
# targets are cross-compiled on Linux. Meson has one platform-independent wheel.
WHEELS = {
    "cmake": ("3.31.10", [
        "ad697643a00d9ba85179590a383c4f7401169b55ebf4b8b2938daf28c6bdeb6d",
        "2f766bb46367e5e0559fa33184653754bce044583a06014dcaebf8e6dff8a1f1",
        "a4a5615f31f692c9b9aa8b365704e4b76172348af6fa40e16fea3f118bb01194",
    ]),
    "meson": ("1.9.2", ["1a284dc1912929098a6462401af58dc49ae3f324e94814a38a8f1020cee07cba"]),
    "ninja": ("1.13.0", [
        "fa2a8bfc62e31b08f83127d1613d10821775a0eb334197154c4d6067b7068ff1",
        "fb46acf6b93b8dd0322adc3a4945452a4e774b75b91293bafcc7b7f8e6517dfa",
        "3d00c692fb717fd511abeb44b8c5d00340c36938c12d6538ba989fe764e79630",
    ]),
}


def requirements(target):
    tools = {"cmake": (3, 17), "meson": (0, 64), "ninja": (1, 8, 2),
             "pkg-config": (0, 29), "autoconf": (2, 69), "automake": (1, 15)}
    tools["glibtoolize" if target.startswith("macos-") else "libtoolize"] = (2, 4)
    if target.endswith("-x64"):
        tools["nasm"] = (2, 14)
    if target == "windows-x64":
        tools["clang-18"] = (18,)
    return tools


def version(command):
    option = "-v" if command == "nasm" else "--version"
    try:
        output = subprocess.check_output([command, option], text=True, stderr=subprocess.STDOUT, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ()
    match = re.search(r"\b\d+\.\d+(?:\.\d+)?", output)
    return tuple(map(int, match[0].split("."))) if match else ()


def install_wheels(names, directory):
    # In particular, Homebrew Meson can pull in a newer Python and rebuild CMake.
    subprocess.run([sys.executable, "-m", "venv", str(directory)], check=True)
    lines = []
    for name in names:
        pin, hashes = WHEELS[name]
        lines.append(f"{name}=={pin}" + "".join(f" --hash=sha256:{h}" for h in hashes))
    pins = directory / "requirements.txt"
    pins.write_text("\n".join(lines) + "\n", encoding="ascii")
    subprocess.run([str(directory / "bin/python3"), "-m", "pip", "install", "--disable-pip-version-check",
                    "--no-cache-dir", "--only-binary=:all:", "--require-hashes", "--no-deps", "-r", str(pins)],
                   check=True)


def prepare(target, directory):
    minimum = requirements(target)
    missing = []
    for name, floor in minimum.items():
        found = version(name)
        if found < floor:
            missing.append(name)
        else:
            print(f"Reuse {name} {'.'.join(map(str, found))}", flush=True)

    aliases = {"glibtoolize": "libtool", "libtoolize": "libtool"}
    if target.startswith("macos-"):
        aliases["pkg-config"] = "pkgconf"
    packages = [aliases.get(name, name) for name in missing if name not in WHEELS]
    if target.startswith("windows-") and not all(map(shutil.which, ("cc", "c++", "make", "ar"))):
        packages.append("build-essential")
    if packages and target.startswith("macos-"):
        env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_INSTALL_CLEANUP="1",
                   HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK="1")
        subprocess.run(["brew", "install", "--force-bottle", *packages], check=True, env=env)
    elif packages and target.startswith("windows-"):
        subprocess.run(["sudo", "apt-get", "update"], check=True)
        subprocess.run(["sudo", "apt-get", "install", "-y", "--no-install-recommends", *packages], check=True)
    # Linux starts in a clean container with its system packages already staged.
    if wheels := [name for name in missing if name in WHEELS]:
        install_wheels(wheels, directory)

    for name in missing:
        if version(name) < minimum[name]:
            floor = ".".join(map(str, minimum[name]))
            raise RuntimeError(f"{target}: {name} >= {floor} required after bootstrap")


if __name__ == "__main__":
    prepare(sys.argv[1], Path("work/tools"))
