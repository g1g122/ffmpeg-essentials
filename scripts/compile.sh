#!/usr/bin/env bash
# Bootstrap build tools only. Libraries come from source/archives.
set -eo pipefail
target=$1
case $target in
    linux-*)
        # Build natively against the oldest supported glibc. Only compiler and
        # build tools come from the distribution, never media or GPU packages.
        docker run --rm -i -v "$PWD:/build" -w /build ubuntu:22.04 bash -es -- "$target" <<'BOOTSTRAP'
export DEBIAN_FRONTEND=noninteractive
asm_tools=()
if [[ $1 == linux-x64 ]]; then asm_tools+=(nasm); fi
apt-get update
apt-get install -y --no-install-recommends build-essential gcc-12 g++-12 linux-libc-dev clang-14 \
    autoconf automake libtool pkg-config ninja-build "${asm_tools[@]}" perl git xz-utils \
    python3 python3-venv ca-certificates
export PATH="$PWD/work/tools/bin:$PATH"
python3 scripts/bootstrap.py "$1"
bash scripts/build.sh "$1"
BOOTSTRAP
        ;;
    windows-*|macos-*)
        export PATH="$PWD/work/tools/bin:$PATH"
        python3 scripts/bootstrap.py "$target"
        bash scripts/build.sh "$target"
        ;;
    *) echo "Unknown platform $target" >&2; exit 2 ;;
esac
