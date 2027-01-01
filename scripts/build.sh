#!/usr/bin/env bash
# Run in a clean directory containing source/ (or pass its absolute path).
set -Ee -o pipefail
export LC_ALL=C
target=$1
os=${target%-*}
arch=${target#*-}
root=$(cd "$(dirname "$0")/.." && pwd)
src=$(cd "${2:-source}" && pwd)
work=$PWD/work
export GIT_CEILING_DIRECTORIES=$work
prefix=$work/prefix
out=$PWD/bin
reports=$PWD/reports
stage=bootstrap
mkdir -p "$prefix/lib/pkgconfig" "$out" "$reports"
record_failure() {
    local rc=$1 line=$2 log
    trap - ERR
    echo "::error title=$target / $stage::line $line failed ($rc)"
    for log in config.log ffbuild/config.log build/meson-logs/meson-log.txt; do
        if [[ -f $log ]]; then
            cp "$log" "$reports/$stage-config.log"
            tail -n 40 "$log"
        fi
    done
    exit "$rc"
}
trap 'record_failure "$?" "$LINENO"' ERR
case $arch in
  x64) cpu=x86_64; codec_arch=x86_64 ;;
  arm64) cpu=aarch64; codec_arch=arm64 ;;
  *) exit 2 ;;
esac
jobs=${JOBS:-$(getconf _NPROCESSORS_ONLN || echo 3)}
export CMAKE_BUILD_PARALLEL_LEVEL=$jobs
export PKG_CONFIG_PATH="" PKG_CONFIG_LIBDIR="$prefix/lib/pkgconfig"
export CFLAGS="-O2 -ffunction-sections -fdata-sections" CXXFLAGS="-O2 -ffunction-sections -fdata-sections"
export CPPFLAGS="-I$prefix/include" LDFLAGS="-L$prefix/lib"
export CC=cc CXX=c++ AR=ar RANLIB=ranlib STRIP=strip
export CMAKE_POLICY_VERSION_MINIMUM=3.5
host=()
build=()
cross=()
meson_args=()
cmake_args=()
extra=()
runtime=-lstdc++
suffix=""
vpx_os=linux
case $os in
  windows)
    triplet=$cpu-w64-mingw32
    python3 "$root/scripts/sources.py" toolchain "$PWD/toolchain"
    export PATH="$PWD/toolchain/bin:$PATH"
    export CC=$triplet-clang CXX=$triplet-clang++ AR=$triplet-ar RANLIB=$triplet-ranlib
    export STRIP=$triplet-strip RC=$triplet-windres
    export CPPFLAGS="$CPPFLAGS -D_WIN32_WINNT=0x0A00"
    host=("--host=$triplet")
    cross=("--cross-prefix=$triplet-")
    cmake_args=(-DCMAKE_SYSTEM_NAME=Windows "-DCMAKE_SYSTEM_PROCESSOR=$cpu"
      "-DCMAKE_RC_COMPILER=$RC" "-DCMAKE_FIND_ROOT_PATH=$prefix;$PWD/toolchain/$triplet"
      -DCMAKE_FIND_ROOT_PATH_MODE_PROGRAM=NEVER -DCMAKE_FIND_ROOT_PATH_MODE_LIBRARY=ONLY
      -DCMAKE_FIND_ROOT_PATH_MODE_INCLUDE=ONLY -DCMAKE_FIND_ROOT_PATH_MODE_PACKAGE=ONLY)
    cat > "$work/windows.ini" <<EOF
[binaries]
c = '$CC'
cpp = '$CXX'
ar = '$AR'
strip = '$STRIP'
windres = '$RC'
pkg-config = 'pkg-config'
nasm = 'nasm'
[host_machine]
system = 'windows'
cpu_family = '$cpu'
cpu = '$cpu'
endian = 'little'
[properties]
needs_exe_wrapper = true
pkg_config_libdir = ['$prefix/lib/pkgconfig']
EOF
    meson_args=("--cross-file=$work/windows.ini")
    extra=(--target-os=mingw32 "--arch=$cpu" --enable-cross-compile
      "--cross-prefix=$triplet-" --extra-cflags=-D_WIN32_WINNT=0x0A00)
    runtime=-lc++
    vpx_os=win64
    suffix=.exe
    ;;
  linux)
    [[ $(uname -m) == "$cpu" ]]
    # GCC 12 recognizes the Armv9-A flags on x265's runtime-selected SVE2 objects.
    export CC=gcc-12 CXX=g++-12
    ;;
  macos)
    [[ $(uname -m) == "$codec_arch" ]]
    export CC=clang CXX=clang++ MACOSX_DEPLOYMENT_TARGET=13.0
    export LIBTOOLIZE=glibtoolize
    build=("--build=$cpu-apple-darwin$(uname -r)")
    runtime=-lc++
    vpx_os=darwin22
    cmake_args=(-DCMAKE_OSX_DEPLOYMENT_TARGET=13.0)
    ;;
  *) exit 2 ;;
esac

step() {
    stage=$1
    echo "=== $target / $stage ==="
    cd "$work/$stage"
}
compile_make() {
    make -j"$jobs"
    make install
}
autoconf_lib() {
    ./configure --prefix="$prefix" --libdir="$prefix/lib" --enable-static --disable-shared \
        "${build[@]}" "${host[@]}" "$@"
    compile_make
}
cmake_configure() {
    local dir=$1
    shift
    cmake -S . -B "$dir" -G Ninja -DCMAKE_INSTALL_PREFIX="$prefix" -DCMAKE_INSTALL_LIBDIR=lib \
        -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DBUILD_TESTING=OFF \
        -DCMAKE_POSITION_INDEPENDENT_CODE=ON -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
        "${cmake_args[@]}" "$@"
}
cmake_lib() {
    cmake_configure build-static "$@"
    cmake --build build-static
    cmake --install build-static
}
meson_lib() {
    meson setup build --prefix="$prefix" --libdir=lib --buildtype=release \
        --default-library=static --wrap-mode=nodownload "${meson_args[@]}" "$@"
    meson compile -C build -j "$jobs"
    meson install -C build --no-rebuild
}

stage=unpack
python3 "$root/scripts/sources.py" unpack "$src" "$target" "$work"

step zlib
cmake_lib -DZLIB_BUILD_SHARED=OFF -DZLIB_BUILD_TESTING=OFF
# zlib 1.4 names the Windows static archive libzs.a but zlib.pc requests -lz.
if [[ -f $prefix/lib/libzs.a ]]; then cp "$prefix/lib/libzs.a" "$prefix/lib/libz.a"; fi
step ogg
autoconf_lib
step vorbis
if [[ $os == macos ]]; then
    # Vorbis 1.3.7's configure adds -force_cpusubtype_ALL on every Darwin host.
    # Use its CMake build with this target's static Ogg, never a Homebrew dylib.
    cmake_lib -DBUILD_FRAMEWORK=OFF "-DOGG_INCLUDE_DIR=$prefix/include" \
        "-DOGG_LIBRARY=$prefix/lib/libogg.a"
    test -s "$prefix/lib/libvorbis.a"
    test -s "$prefix/lib/libvorbisenc.a"
else
    autoconf_lib --disable-oggtest --with-ogg="$prefix"
fi
step opus
opus_flags=(-DOPUS_BUILD_PROGRAMS=OFF -DOPUS_BUILD_TESTING=OFF)
if [[ $target == windows-arm64 ]]; then
    # Windows ARM64 guarantees NEON, but Opus's Windows CPU probe requires MSVC.
    # 1.6.1 gates the NEON kernel declarations on the same option as the probe.
    CFLAGS="$CFLAGS -DOPUS_ARM_MAY_HAVE_NEON -DOPUS_ARM_MAY_HAVE_NEON_INTR" \
        cmake_lib "${opus_flags[@]}" -DOPUS_MAY_HAVE_NEON=OFF -DOPUS_PRESUME_NEON=ON
    "$triplet-nm" --defined-only "$prefix/lib/libopus.a" | grep ' T celt_inner_prod_neon$' >/dev/null || {
        echo "::error title=$target / opus::Expected NEON kernel missing from libopus.a"
        exit 1
    }
else
    cmake_lib "${opus_flags[@]}"
fi
step lame
# Legacy configure probes require pre-C23 rules on newer GCC/Clang.
CFLAGS="$CFLAGS -std=gnu11 -Wno-error=implicit-function-declaration -Wno-error=incompatible-pointer-types" \
    autoconf_lib --disable-frontend --disable-decoder --disable-nasm
step webp
cmake_lib -DWEBP_BUILD_ANIM_UTILS=OFF -DWEBP_BUILD_CWEBP=OFF -DWEBP_BUILD_DWEBP=OFF \
    -DWEBP_BUILD_GIF2WEBP=OFF -DWEBP_BUILD_IMG2WEBP=OFF -DWEBP_BUILD_VWEBP=OFF \
    -DWEBP_BUILD_WEBPINFO=OFF -DWEBP_BUILD_WEBPMUX=OFF -DWEBP_BUILD_EXTRAS=OFF
step vpx
CROSS="${triplet:+$triplet-}" LD="$CC" ./configure --target="$codec_arch-$vpx_os-gcc" \
    --prefix="$prefix" --disable-examples --disable-tools --disable-docs --disable-unit-tests \
    --disable-webm-io --disable-libyuv --enable-vp9-highbitdepth --disable-shared --enable-static
compile_make
step x264
./configure --prefix="$prefix" --enable-static --disable-cli --enable-pic \
    --disable-opencl "${host[@]}" "${cross[@]}"
compile_make
step x265
cd source
# As in x265's multilib build, only the 8-bit frontend exports the C API.
x265_flags=(-DENABLE_SHARED=OFF -DENABLE_CLI=OFF -DENABLE_LIBNUMA=OFF -DENABLE_PIC=ON
    -DNATIVE_BUILD=OFF -DGIT_ARCHETYPE=1 -DLIB_INSTALL_DIR=lib)
cmake_configure build-10 "${x265_flags[@]}" -DHIGH_BIT_DEPTH=ON -DMAIN12=OFF -DEXPORT_C_API=OFF
cmake --build build-10 --target x265-static
cmake_lib "${x265_flags[@]}" -DHIGH_BIT_DEPTH=OFF -DEXPORT_C_API=ON \
    -DEXTRA_LIB="$PWD/build-10/libx265.a" -DLINKED_10BIT=ON
# Both libraries contain members with identical filenames and distinct namespaces.
# Combine archives directly; extracting their members would overwrite one depth.
if [[ $os == macos ]]; then
    /usr/bin/libtool -static -o libx265.a build-static/libx265.a build-10/libx265.a
else
    "$AR" -M <<'EOF'
CREATE libx265.a
ADDLIB build-static/libx265.a
ADDLIB build-10/libx265.a
SAVE
END
EOF
fi
"$RANLIB" libx265.a
cp libx265.a "$prefix/lib/libx265.a"
if [[ $os != macos ]]; then
    # Avoid implicit dynamic GCC/LLVM runtime inputs inferred by CMake.
    # The C++ linker driver supplies the static compiler runtimes.
    sed -i 's/^Libs.private:.*/Libs.private: -lm/' "$prefix/lib/pkgconfig/x265.pc"
fi
step aom
cmake_lib -DAOM_TARGET_CPU="$codec_arch" -DENABLE_NASM=ON -DENABLE_TESTS=OFF -DENABLE_DOCS=OFF \
    -DENABLE_APPS=OFF -DENABLE_TOOLS=OFF -DENABLE_EXAMPLES=OFF -DCONFIG_WEBM_IO=0 -DCONFIG_LIBYUV=0
step dav1d
meson_lib -Denable_tests=false -Denable_tools=false -Denable_examples=false
step zimg
zimg_cxxflags=$CXXFLAGS
if [[ $os == windows ]]; then
    # zimg 3.0.6 uses std::exception_ptr without including <exception>.
    # LLVM-MinGW's libc++ no longer includes it transitively.
    zimg_cxxflags+=" -include exception"
fi
if [[ $target == windows-arm64 ]]; then
    # zimg requests Windows.h while MinGW on the case-sensitive build host ships windows.h.
    printf '#include <windows.h>\n' > "$prefix/include/Windows.h"
fi
autoreconf -fiv
CXXFLAGS="$zimg_cxxflags" STL_LIBS="$runtime" autoconf_lib
step freetype
meson_lib -Dzlib=system -Dbrotli=disabled -Dbzip2=disabled -Dharfbuzz=disabled -Dpng=disabled -Dhvf=disabled
step fribidi
meson_lib -Ddocs=false -Dtests=false -Dbin=false
step harfbuzz
meson_lib -Dauto_features=disabled -Dfreetype=enabled -Dtests=disabled -Dutilities=disabled \
    -Dsubset=disabled -Dvector=disabled -Draster=disabled -Dgpu=disabled
step ass
meson_lib -Dfontconfig=disabled -Dlibunibreak=disabled -Drequire-system-font-provider=false \
    -Dtest=disabled -Dcompare=disabled -Dprofile=disabled -Dcheckasm=disabled

gpu_packages=()
gpu_features=()
if [[ $os == linux ]]; then
    # DRM render nodes work without an X/Wayland session. Only the driver
    # modules are loaded at runtime, from the host rather than our prefix.
    step libdrm
    meson_lib -Dauto_features=disabled -Dtests=false -Dudev=false
    multiarch=$("$CC" -print-multiarch)
    step libva
    # Upstream Meson explicitly builds shared_library(), so use libtool.
    mkdir -p m4
    autoreconf -fi
    autoconf_lib --enable-drm --disable-x11 --disable-glx --disable-wayland --disable-docs \
        --sysconfdir=/etc --with-drivers-path="/usr/lib/$multiarch/dri:/usr/lib64/dri:/usr/lib/dri"
    printf '\nRequires.private: libdrm\n' >> "$prefix/lib/pkgconfig/libva-drm.pc"
    printf '\nLibs.private: -ldl -lpthread\n' >> "$prefix/lib/pkgconfig/libva.pc"
    for lib in drm va va-drm; do test -s "$prefix/lib/lib$lib.a"; done
    gpu_packages+=(libva-drm libva libdrm)
    gpu_features+=(CONFIG_VAAPI HAVE_VAAPI_DRM CONFIG_LIBDRM CONFIG_V4L2_M2M)
fi
if [[ $target == windows-x64 || $target == linux-x64 ]]; then
    # Static dispatcher only. The Intel implementation comes from the host.
    step libvpl
    vpl_args=(-DINSTALL_LIB=OFF)
    if [[ $os == linux ]]; then
        vpl_args+=("-DMFX_MODULES_DIR=/usr/lib/$multiarch" -DENABLE_LIBDIR_IN_RUNTIME_SEARCH=OFF)
    fi
    cmake_lib -DBUILD_SHARED_LIBS=OFF -DBUILD_TESTS=OFF -DBUILD_EXAMPLES=OFF \
        -DINSTALL_EXAMPLES=OFF -DINSTALL_DEV=ON "${vpl_args[@]}"
    # libvpl's INSTALL_DEV rule explicitly installs ARCHIVE only on Windows.
    if [[ $os == linux ]]; then install -m 644 build-static/libvpl.a "$prefix/lib/"; fi
    test -s "$prefix/lib/libvpl.a"
    gpu_packages+=(vpl)
    gpu_features+=(CONFIG_LIBVPL)
fi
if [[ $target == windows-x64 ]]; then
    step amf-headers
    cp -R amf/public/include "$prefix/include/AMF"
    gpu_features+=(CONFIG_AMF)
fi
if [[ $target == windows-x64 || $os == linux ]]; then
    step nv-codec-headers
    make PREFIX="$prefix" install
    gpu_packages+=(ffnvcodec)
    gpu_features+=(CONFIG_FFNVCODEC CONFIG_CUDA CONFIG_CUDA_LLVM CONFIG_NVENC CONFIG_NVDEC CONFIG_CUVID)
    stage=cuda-llvm
    # FFmpeg calls both CUDA compilers "nvcc". Use the host LLVM PTX backend,
    # never the MinGW cross compiler, CUDA Toolkit, or proprietary assembler.
    cuda_clang=/usr/bin/clang-18
    if [[ $os == linux ]]; then cuda_clang=/usr/bin/clang-14; fi
    "$cuda_clang" --print-targets | grep nvptx64 >/dev/null
    extra+=("--nvcc=$cuda_clang" "--nvccflags=--cuda-gpu-arch=sm_52 -O2")
fi

step ffmpeg
if [[ $os == linux ]]; then
    # Some .pc files pass -lstdc++ explicitly, bypassing -static-libstdc++.
    # Resolve those references to the same GCC archives as the linker driver.
    for lib in libstdc++.a libatomic.a; do
        archive=$("$CXX" "-print-file-name=$lib")
        test -s "$archive"
        ln -s "$archive" "$prefix/lib/$lib"
    done
fi
pkg-config --static --print-errors --libs zlib x264 x265 aom dav1d vpx opus vorbisenc \
    libwebp libwebpmux zimg libass freetype2 fribidi harfbuzz "${gpu_packages[@]}" > "$reports/libraries.txt"
# Select only the reviewed features. Avoid -march=native and host package discovery.
flags=()
while IFS= read -r flag; do flags+=("$flag"); done < <(
    python3 -c 'import json, sys
p = json.load(open(sys.argv[1]))
print(*p["flags"], *p["platforms"][sys.argv[2]], *p["targets"].get(sys.argv[3], []), sep="\n")' \
        "$root/config/profile.json" "$os" "$target"
)
if [[ $os == macos ]]; then
    LDFLAGS="$LDFLAGS -Wl,-dead_strip"
elif [[ $os == linux ]]; then
    LDFLAGS="$LDFLAGS -static-libgcc -static-libstdc++ -Wl,--gc-sections -Wl,--as-needed"
else
    LDFLAGS="$LDFLAGS -static -Wl,--gc-sections"
fi
flags+=("${extra[@]}" "--prefix=$prefix" "--cc=$CC" "--cxx=$CXX" "--ld=$CXX"
    "--ar=$AR" "--ranlib=$RANLIB" "--strip=$STRIP" --pkg-config=pkg-config
    --pkg-config-flags=--static "--extra-cflags=-I$prefix/include" "--extra-ldflags=$LDFLAGS")
python3 "$root/scripts/record.py" "$src" "$target" "$reports" "${flags[@]}"
# FFmpeg's configure dumps the entire shell environment to its log. Start clean.
env -i PATH="$PATH" HOME="$HOME" LC_ALL=C PKG_CONFIG_LIBDIR="$PKG_CONFIG_LIBDIR" \
    CFLAGS="$CFLAGS" CXXFLAGS="$CXXFLAGS" CPPFLAGS="$CPPFLAGS" \
    ${MACOSX_DEPLOYMENT_TARGET:+MACOSX_DEPLOYMENT_TARGET=$MACOSX_DEPLOYMENT_TARGET} \
    ./configure "${flags[@]}"
cp config.h config_components.h ffbuild/config.mak "$reports/"
for feature in "${gpu_features[@]}"; do
    grep -qx "#define $feature 1" config.h || {
        echo "::error title=$target / configure::Missing $feature"
        exit 1
    }
done
make -j"$jobs" "ffmpeg$suffix" "ffprobe$suffix"
for tool in ffmpeg ffprobe; do
    cp "$tool$suffix" "$out/"
    if [[ $os == macos ]]; then codesign --force --sign - "$out/$tool"; fi
done
