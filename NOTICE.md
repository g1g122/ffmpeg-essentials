# FFmpeg Essentials

Project scripts, tests and documentation use the MIT license (project/LICENSE).
FFmpeg and FFprobe are distributed under GPL-3.0-or-later
(ffmpeg/COPYING.GPLv3). Third-party components retain their own licenses.
This software is distributed without warranty. FFmpeg is a project of the
FFmpeg developers. This independent distribution is not endorsed by them.

Keep the licenses directory with either executable. AUDIT.json identifies
applicable targets. Each SOURCE-NOTICES.txt gives source paths, line
numbers and original notices. See dependencies.json for versions, source
URLs and checksums. SOURCE.txt identifies the corresponding upstream
sources and build scripts for this build. Actions intermediates share
source artifacts from the same run. Preview and candidate bundles include
the source archive. Published releases provide it alongside the binaries.

## Third-party acknowledgments

This software is based in part on the work of the Independent JPEG Group.

FFmpeg includes IJG-derived DCT routines in libavcodec/jfdctfst.c,
libavcodec/jfdctint_template.c and libavcodec/jrevdct.c. This distribution
makes no additions, deletions or other changes to those upstream FFmpeg
files. See ffmpeg/SOURCE-NOTICES.txt for Thomas G. Lane's individual
copyrights, terms and disclaimers. Retain that acknowledgment in the
documentation accompanying executable copies.

Keep ffmpeg/ijg/3/README and ffmpeg/ijg/6a/README unaltered.
The upstream FFmpeg sources already adapt the DCT code. They replace
the original JPEG library interfaces with FFmpeg headers and entry
points, split the forward transforms into row and column work, add
2-4-8 variants, use a bit-depth template for the slow forward DCT and
include sparse inverse transforms and put/add output routines.
Do not use IJG authors' names to advertise derived products. Product
vendors assume responsibility for warranty and liability claims.

IJG archive sources and SHA-256

- https://www.nic.funet.fi/pub/sci/graphics/packages/jpeg/jpegsrc.v3.tar.Z
  dde88d8d856b198b008c970e8a31319bb077fe3b6c5a46f8dcd00cbbc81c4cdf
- https://www.ijg.org/files/jpegsrc.v6a.tar.gz
  0e963fdd29d5049f61f3dc137bdc9437473a0ad505dbcfc8925f0fcad46c5929

Additional source attributions and terms for Glumpy and YAE are in
ffmpeg/ATTRIBUTIONS.txt. See ffmpeg/SOURCE-NOTICES.txt for the original
FFmpeg file notices, including the Boost Software License text.

Portions of this software are copyright © 2026 The FreeType Project
(https://freetype.org/). All rights reserved.
FreeType's BDF, PCF and hash code has additional terms. See
freetype/SOURCE-NOTICES.txt for the notices of Computing Research Labs,
New Mexico State University, Francesco Zappa Nardelli and The Open Group.
Keep both freetype/src/bdf/README and freetype/src/pcf/README with their
separate original copyright dates, terms and credits.
Unicode data and software notices are included in unicode/LICENSE.txt
(https://www.unicode.org/license.txt) and the respective source notices.
This product uses LAME (https://lame.sourceforge.io/), the x264 project,
x265 by MulticoreWare, Xiph.Org libraries and other third-party software
identified in the enclosed notices.

## Platform components

Windows builds use MinGW-w64 and LLVM runtime libraries. Linux builds
statically link libdrm, libva and GCC runtime libraries under their
respective terms. See gcc/COPYING.RUNTIME for the GCC Runtime Library
Exception 3.1 and ffmpeg/COPYING.GPLv3 for the GPLv3 text.

Windows x64 and Linux x64 use the Intel oneVPL dispatcher. Windows x64
and both Linux targets use FFmpeg nv-codec-headers. Windows x64 also
uses AMD Advanced Media Framework headers. See libvpl, nv-codec-headers
and amf-headers for MIT terms and credits. GPU drivers and vendor codec
runtimes are supplied separately by the device vendors.
