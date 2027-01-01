"""Check Linux executables against the Ubuntu 22.04 glibc ABI without running them."""

import os
import re
import subprocess
from pathlib import Path


# ELF e_machine and the exact PT_INTERP path for each supported ABI.
ABI = {
    "x64": (62, "/lib64/ld-linux-x86-64.so.2"),
    "arm64": (183, "/lib/ld-linux-aarch64.so.1"),
}
LIBRARIES = {
    "libc.so.6", "libm.so.6", "libpthread.so.0", "libdl.so.2",
    "librt.so.1", "libresolv.so.2", "libmvec.so.1",
}
GLIBC_MAX = (2, 35)


def _version(name):
    match = re.fullmatch(r"GLIBC_(2\.[0-9]+(?:\.[0-9]+)?)", name)
    if not match:
        raise ValueError(f"unsupported ELF symbol version: {name}")
    return tuple(map(int, match[1].split(".")))


def validate(record, arch):
    """Recheck the recorded ABI during packaging, including on non-Linux hosts."""
    if arch not in ABI or not isinstance(record, dict):
        raise ValueError(f"invalid ELF report for {arch}")
    machine, interpreter = ABI[arch]
    if record.get("machine") != machine:
        raise ValueError(f"wrong ELF architecture for {arch}")
    if record.get("interpreter") != interpreter:
        raise ValueError(f"unexpected ELF interpreter: {record.get('interpreter')}")
    if record.get("rpath") is not False or record.get("runpath") is not False:
        raise ValueError("ELF must have no RPATH or RUNPATH")
    for key in ("needed", "glibc"):
        values = record.get(key)
        if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
            raise ValueError(f"missing or invalid ELF {key} list")
    allowed = LIBRARIES | {interpreter.rsplit("/", 1)[1]}
    if unexpected := set(record["needed"]) - allowed:
        raise ValueError(f"unexpected ELF dependencies: {sorted(unexpected)}")
    if "libc.so.6" not in record["needed"]:
        raise ValueError("missing ELF dependency on libc.so.6")
    for name in record["glibc"]:
        if _version(name) > GLIBC_MAX:
            raise ValueError(f"{name} exceeds glibc {'.'.join(map(str, GLIBC_MAX))}")


def inspect(path, arch):
    """Extract the loader, dynamic dependencies and required symbol versions with GNU readelf."""
    with Path(path).open("rb") as stream:
        header = stream.read(20)
    machine = int.from_bytes(header[18:20], "little")
    if (len(header) != 20 or header[:6] != b"\x7fELF\x02\x01" or
            arch not in ABI or machine != ABI[arch][0]):
        raise ValueError(f"wrong ELF architecture for {arch}")

    tables = subprocess.check_output(["readelf", "-W", "-l", "-d", "-V", "--", path],
                                     text=True, env={**os.environ, "LC_ALL": "C"})
    loaders = re.findall(r"\[Requesting program interpreter: ([^\]\n]+)\][ \t]*$", tables, re.MULTILINE)
    if len(loaders) != 1:
        raise ValueError("expected one ELF interpreter")
    needed = re.findall(r"\(NEEDED\)\s+Shared library: \[([^\]\n]+)\][ \t]*$", tables, re.MULTILINE)
    if len(needed) != tables.count("(NEEDED)"):
        raise ValueError("unrecognized ELF NEEDED entry")
    if re.search(r"\((?:AUDIT|DEPAUDIT|FILTER|AUXILIARY)\)", tables):
        raise ValueError("unexpected ELF runtime library directive")

    # Only .gnu.version_r describes imported versions. Check the counts so a
    # truncated or unfamiliar entry cannot hide a newer or private requirement.
    needs = tables.partition("Version needs section ")[2]
    total = re.match(r".* contains ([0-9]+) entr(?:y|ies):", needs)
    files = re.findall(r"\bFile:\s+(\S+)\s+Cnt:\s+([0-9]+)", needs)
    versions = re.findall(r"\bName:\s+(\S+)\s+Flags:", needs)
    if (not total or len(files) != int(total[1]) or any(lib not in needed for lib, _ in files)
            or len(versions) != needs.count("Name:") or len(versions) != sum(int(count) for _, count in files)):
        raise ValueError("inconsistent ELF version needs section")
    record = {
        "machine": machine, "interpreter": loaders[0], "needed": sorted(needed),
        "glibc": sorted(set(versions), key=_version),
        "rpath": "(RPATH)" in tables, "runpath": "(RUNPATH)" in tables,
    }
    validate(record, arch)
    return record
