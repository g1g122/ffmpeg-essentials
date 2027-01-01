# 第三方许可与再分发

本项目自编的脚本、测试工具和文档采用 [MIT](../LICENSE)。发行的 FFmpeg 与 FFprobe 采用 GPL-3.0-or-later。各组件保留原始许可、版权及免责声明。参见 [FFmpeg 许可说明](https://ffmpeg.org/legal.html)。

## 随包材料

| 文件 | 内容 |
| --- | --- |
| `licenses/NOTICE.md` | [发行声明和必要致谢](../NOTICE.md)，包括 IJG、FreeType 和 LAME |
| `licenses/<组件>/` | 许可证、版权声明及相关材料。`SOURCE-NOTICES.txt` 按源码路径和行号列出文件内的独立声明 |
| `licenses/AUDIT.json` | 适用目标、源码和声明摘要。完整发行包包含六个目标所需材料的并集 |
| `dependencies.json`、`build.json` | 版本、来源、SHA-256、许可及当前平台的构建输入 |
| `SOURCE.txt` | 本次构建的对应源码位置、构建提交、运行 ID 和源码准备批次 |

开发调试和兼容性验证用的单平台测试包适用相同许可，尚未完成六个目标的正式发行验收。Actions 编译中间包和平台测试包使用[同次运行的共享源码](maintenance.md#actions-产物与对应源码)，中间包的许可和清单位于 `source/`。预览包和候选包各自附带完整对应源码。正式发行的源码和许可归档与程序在同一 Release 长期提供。

## 组件与许可

下表概述主要许可。各版本的具体条款以发行包中的原文为准。

| 组件 | 许可及独立声明 |
| --- | --- |
| FFmpeg | GPL、LGPL 原文及 CREDITS。另附 IJG 的 DCT 声明及两份 README、`ffmpeg/ATTRIBUTIONS.txt` 和文件内的 Boost、BSD、ISC、MIT 等条款 |
| FreeType | 采用 [FreeType License](https://github.com/freetype/freetype/blob/VER-2-15-0/LICENSE.TXT)，保留双许可说明。BDF、PCF 和 fthash 另有独立声明及驱动 README |
| FriBidi、HarfBuzz、libass | 分别采用 LGPL-2.1-or-later、MIT、ISC。另含 [Unicode](https://www.unicode.org/license.txt)、微软 USE 数据、wyhash 和汇编代码声明 |
| zlib、zimg | Zlib、WTFPL v2 |
| Ogg、Vorbis、Opus | BSD 系列。另含 Vorbis 的 GSM 派生代码、Opus 的 KISS FFT、CELT、SILK 等声明 |
| LAME | LGPL-2.0-or-later，包含 ReplayGain 声明、贡献者及上游使用说明 |
| WebP、VPX、AOM、dav1d | BSD 系列及各自的专利文件。另含 SharpYUV、fastfeat、vector 和汇编宏等声明 |
| x264、x265 | GPL-2.0-or-later，保留各库的独立汇编宏声明 |
| oneVPL、nv-codec-headers、AMF 头文件、libdrm、libva | MIT 等逐文件条款，含独立版权声明和厂商声明。显卡驱动由运行环境提供 |

Windows 包含 MinGW-w64 和 LLVM 运行库，适用 ZPL-2.1、BSD、MIT、[Apache-2.0 及 LLVM 例外](https://llvm.org/LICENSE.txt)等条款。Linux 静态链接的 libgcc、libstdc++ 随附 GPLv3 和 [GCC Runtime Library Exception 3.1](https://gcc.gnu.org/onlinedocs/libstdc++/manual/license.html)。Windows 系统 DLL、Linux glibc、macOS 系统 libc++ 和框架由操作系统提供。

## 再分发

1. 即使只分发一个程序，也请保留 `licenses/`、`dependencies.json` 和 `SOURCE.txt`，并在随附文档保留 `NOTICE.md` 中的必要致谢。同一构建的 `-licenses.zip` 提供与 `licenses/` 相同的许可和声明。Actions 产物有保留期限，再分发时请保存并提供匹配的源码。
2. 按实际交付方式履行 [GPLv3 第 6 节](https://www.gnu.org/licenses/gpl-3.0.html#section6) 的对应源码义务。`-source.tar.xz` 包含上游原始归档、签名、依赖、构建脚本、配置及许可文件。通过网络提供下载时，应在二进制文件旁清楚标明对应源码的获取方式并确保可免费获取。修改或重新构建后需提供匹配的源码。
3. 保留适用的专利文件和商标声明。商业分发时按具体用途另行评估编解码专利、商标及厂商组件条款。
