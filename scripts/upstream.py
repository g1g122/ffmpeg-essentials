"""Discover FFmpeg releases and authenticate the signed source archive."""

import argparse
import hashlib
from html.parser import HTMLParser
from http.client import IncompleteRead
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen


DOWNLOAD_PAGE = "https://ffmpeg.org/download.html"
RELEASES = "https://ffmpeg.org/releases/"
# Compare against the "Release Verification" section of DOWNLOAD_PAGE on rotation.
SIGNER = "FCF986EA15E6E293A5644F10B4322F04D67658D8"
PUBLIC_KEY = Path(__file__).resolve().parents[1] / "config" / "ffmpeg-release.asc"
NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = rf"{NUMBER}\.{NUMBER}(?:\.{NUMBER})?"


def version_key(version: str) -> tuple[int, int, int]:
    """Compare release branches first, then the maintenance number."""
    if not re.fullmatch(VERSION, version):
        raise ValueError(f"Expected a formal FFmpeg version (e.g. 9.1 or 9.0.3), got {version!r}")
    major, minor, *patch = version.split(".")
    return int(major), int(minor), int(patch[0]) if patch else 0


class _OfficialLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.archives = set()
        self.signatures = set()

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        link = urljoin(DOWNLOAD_PAGE, dict(attrs).get("href") or "")
        match = re.fullmatch(rf"{re.escape(RELEASES)}ffmpeg-({VERSION})\.tar\.xz(\.asc)?", link)
        if match:
            group = self.signatures if match[2] else self.archives
            group.add(match[1])


def latest_from_page(html: str) -> str:
    links = _OfficialLinks()
    links.feed(html)
    links.close()
    if not links.archives:
        raise ValueError(f"No stable FFmpeg links found on {DOWNLOAD_PAGE}")
    newest = max(links.archives, key=version_key)
    if newest not in links.signatures:
        raise ValueError(f"Missing official OpenPGP signature link for FFmpeg {newest}")
    return newest


def download(url: str, destination: Path, limit: int = 256 * 1024 * 1024) -> None:
    """Download over HTTPS, retrying transient errors without caching partial files."""
    if not url.startswith("https://"):
        raise ValueError("Expected an HTTPS URL")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        partial = Path(tmp) / "download"
        for attempt in range(3):
            try:
                with urlopen(Request(url, headers={"User-Agent": "FFmpeg-Essentials"}), timeout=90) as response:
                    if not response.url.startswith("https://") or response.status != 200:
                        raise ValueError(f"Unexpected response from {url}")
                    with partial.open("wb") as stream:
                        while chunk := response.read(1024 * 1024):
                            if stream.tell() + len(chunk) > limit:
                                raise ValueError(f"Download exceeds {limit} bytes: {url}")
                            stream.write(chunk)
                        length = response.headers.get("Content-Length")
                        if length and stream.tell() != int(length):
                            raise IncompleteRead(b"", int(length) - stream.tell())
                partial.replace(destination)
                return
            except (URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
                if attempt == 2 or (
                    isinstance(error, HTTPError) and error.code < 500 and error.code not in (408, 429)
                ):
                    raise
                time.sleep(2 ** attempt)


def latest() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "download.html"
        download(DOWNLOAD_PAGE, page, 2 * 1024 * 1024)
        return latest_from_page(page.read_text(encoding="utf-8"))


def _verify_signature(archive: Path, signature: Path) -> None:
    # Ignore user config and local keyrings. Require a machine-readable VALIDSIG
    # from the exact release key, even if more keys were added to the .asc file.
    with tempfile.TemporaryDirectory() as home:
        gpg = ["gpg", "--no-options", "--homedir", ".", "--batch", "--no-autostart"]
        # A bare --keyring name is resolved under --homedir by GnuPG. Absolute
        # Windows paths can be misinterpreted as URLs by MSYS GnuPG.
        keyring = "ffmpeg.gpg"
        subprocess.run([*gpg, "--dearmor", "--output", keyring, str(PUBLIC_KEY)], check=True, cwd=home)
        result = subprocess.run(
            [*gpg, "--no-default-keyring", "--keyring", keyring, "--no-auto-key-retrieve",
             "--status-fd", "1", "--verify", str(signature.resolve()), str(archive.resolve())],
            check=True, stdout=subprocess.PIPE, cwd=home,
        )
    # A revoked or expired key can still yield VALIDSIG but not GOODSIG.
    valid = re.findall(rb"^\[GNUPG:\] VALIDSIG ([A-F0-9]+) ", result.stdout, re.MULTILINE)
    status = re.findall(rb"^\[GNUPG:\] (GOODSIG|BADSIG|EXPSIG|EXPKEYSIG|REVKEYSIG|ERRSIG) ",
                        result.stdout, re.MULTILINE)
    if status != [b"GOODSIG"] or valid != [SIGNER.encode("ascii")]:
        raise ValueError(f"{archive.name}: expected exactly one valid signature by {SIGNER}")


def _sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def verify_files(version: str, destination: Path) -> dict:
    """Authenticate archived sources offline, including their claimed version."""
    version_key(version)
    archive = destination / f"ffmpeg-{version}.tar.xz"
    signature = destination / (archive.name + ".asc")
    _verify_signature(archive, signature)
    # A valid signature also verifies if an older pair of files is renamed.
    # RELEASE is present in both old (VERSION) and new (FF_VERSION) archives.
    with tarfile.open(archive, "r:xz") as source:
        try:
            info = source.getmember(f"ffmpeg-{version}/RELEASE")
        except KeyError as error:
            raise ValueError(f"Missing RELEASE for FFmpeg {version}") from error
        if not info.isfile() or info.size > 64:
            raise ValueError("Invalid FFmpeg RELEASE file")
        with source.extractfile(info) as stream:
            if stream.read().strip() != version.encode("ascii"):
                raise ValueError(f"Signed FFmpeg RELEASE does not match {version}")
    return {
        "version": version,
        "url": RELEASES + archive.name,
        "file": archive.name,
        "sha256": _sha256(archive),
        "signature_sha256": _sha256(signature),
        "signer": SIGNER,
    }


def verify_download(version: str, destination: Path) -> dict:
    """Only expose the downloaded pair after signature and version checks."""
    version_key(version)
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        archive = Path(tmp) / f"ffmpeg-{version}.tar.xz"
        signature = Path(tmp) / (archive.name + ".asc")
        download(RELEASES + signature.name, signature, 64 * 1024)
        download(RELEASES + archive.name, archive)
        result = verify_files(version, Path(tmp))
        for path in (archive, signature):
            path.replace(destination / path.name)
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="formal version to download (default: latest)")
    parser.add_argument("--destination", type=Path, help="directory for the archive and signature")
    parser.add_argument("--offline", action="store_true", help="verify an existing pair of files")
    args = parser.parse_args()
    if args.offline and not (args.destination and args.version):
        parser.error("--offline requires --version and --destination")
    if args.version and not args.destination:
        parser.error("--version requires --destination")
    if args.destination:
        verify = verify_files if args.offline else verify_download
        print(json.dumps(verify(args.version or latest(), args.destination), indent=2))
    else:
        print(latest())
