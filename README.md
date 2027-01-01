# FFmpeg Essentials

为桌面应用开发、媒体管理和日常转码提供 Windows、macOS、Linux 的 **FFmpeg 与 FFprobe** 预编译包。每个平台提供 x64 和 ARM64 两种架构，每个目标只有一种 GPL Essentials 构建。

[下载发行版](https://github.com/g1g122/ffmpeg-essentials/releases) · [已知兼容性问题](docs/known-issues.md) · [本地验证](docs/local.md) · [构建与维护](docs/maintenance.md)

> [!WARNING]
> FFmpeg 9.1 在一台 Windows 11 双显卡笔记本上使用 Intel 组件通过 `av1_mf` 编码时，命令成功但 MP4 损坏。请保留原片并回读验证。该机已验证 `libaom-av1` 和 `av1_nvenc` 可用。

## 项目初衷

项目源于个人软件开发中集成和再分发 FFmpeg 的需求。自行构建便于掌握编译配置、锁定依赖、提供准确的对应源码和许可材料，并持续跟进上游更新。希望有类似需求的开发者和普通用户都能方便地使用和查验这些版本。

项目独立维护，使用验签通过的 FFmpeg 官方正式稳定版原始源码，不应用自维护的源码补丁，保留官方默认行为。功能取舍参考 [Gyan Essentials](https://www.gyan.dev/ffmpeg/builds/)，跨平台构建参考 [FFmpeg-Builds](https://github.com/FFmpeg-Builds/FFmpeg-Builds)。为控制体积，静态集成核心和常用媒体库，省去 FFplay、独立采集设备和专业插件，不提供共享库、LGPL、Full 或 Nonfree 版本。

## 下载与使用

1. 在 [GitHub Releases](https://github.com/g1g122/ffmpeg-essentials/releases) 选择正式标签 `v<FFmpeg 官方版本>-r<发行序号>`，按系统与架构下载。
2. 用同标签 `SHA256SUMS` 核对文件后解压，保留 `bin/` 下的可执行权限。Windows 使用 `.exe`。集成方可从 `manifest.json` 的 `results[目标].archive` 获取文件名，再从 `assets[文件名]` 读取下载地址和 SHA-256。
3. 在解压目录中运行以下命令，查看流信息并生成缩略图。

```sh
./bin/ffprobe -v error -show_streams -show_format -of json input.mp4
./bin/ffmpeg -n -i input.mp4 -vf "thumbnail,scale=640:-2" -frames:v 1 preview.jpg
```

GitHub Actions 中的单平台测试包用于开发调试和兼容性验证，尚未完成全部六个目标的正式发行验收，适用与正式包相同的开源许可。预览包和完整候选包均内含对应源码。编译中间包及平台测试包按 `SOURCE.txt` 获取[同次运行的共享源码](docs/maintenance.md#actions-产物与对应源码)。

## 功能范围

| 类别 | 主要支持 |
| --- | --- |
| 图片 | JPEG、PNG、WebP、AVIF 编解码，HEIC/HEIF 读取、网格拼接、主图选择、方向与镜像 |
| 视频 | H.264、HEVC 8/10 位、AV1、VP9，含 x264、x265、libaom、dav1d、libvpx。测试覆盖 4K 60 fps、240 fps 短片及可变帧率 |
| 音频与容器 | 原生 AAC、MP3、FLAC、Opus、Vorbis。常用容器包括 MP4、MOV、Matroska、WebM、Ogg |
| 媒体处理 | 探测流和帧、读取时间与 GPS、抽帧、缩放、裁剪、旋转、叠加、ASS 字幕、音频重采样。`zscale` 和 `tonemap` 支持 HDR10/PQ、HLG 转 SDR |
| 复合照片 | [仓库测试工具](scripts/photos.py)可核对 Apple 实况照片的图片与 MOV 配对标识，解析声明了视频位置的 Android 动态照片。工具不随二进制包分发 |

HEIC 网格需选择图像组。杜比视界仅尝试处理标记一致的 Profile 8.1 或 8.4 兼容基础层。详见[图片与 HDR 示例](docs/local.md#图片与-hdr)。

## 平台与硬件加速

| 目标 | 系统设计下限 | 编入的主要接口 |
| --- | --- | --- |
| `windows-x64` | Windows 10 22H2 | DXVA2、D3D11VA、D3D12VA、Media Foundation、QSV、NVENC/NVDEC/CUVID、CUDA、AMF |
| `windows-arm64` | Windows 11 | DXVA2、D3D11VA、D3D12VA、Media Foundation |
| `macos-x64`、`macos-arm64` | macOS 13 | VideoToolbox、AudioToolbox |
| `linux-x64` | glibc 2.35 | VA-API、QSV、NVENC/NVDEC/CUVID、CUDA、V4L2 M2M |
| `linux-arm64` | glibc 2.35 | VA-API、NVENC/NVDEC/CUVID、CUDA、V4L2 M2M |

- **软件处理**无需另装 FFmpeg、编解码库或 GPU 驱动。启用运行时 CPU 检测，各库按设备能力使用 SSE、AVX、AVX2、AVX-512、NEON、SVE 等优化。
- **硬件处理**由调用方选择设备和参数，实际支持取决于系统、驱动、格式和位深。解码、编码、缩放分别验证。CUDA 滤镜采用 LLVM 编译，[对应头文件](https://github.com/FFmpeg/nv-codec-headers/tree/n12.1.14.0)列出的 NVIDIA 驱动下限为 Windows 531.61、Linux 530.41.03。不含 CUDA-NVCC、libnpp、libfdk-aac 或厂商驱动。
- **系统依赖**包括 Windows 系统 DLL、UCRT 和按需使用的媒体组件，macOS 系统框架，Linux 系统加载器与 glibc。macOS 程序采用临时签名，未公证。Linux 静态集成 libdrm、libva 和 x64 oneVPL 调度库，运行时按需加载驱动，纯 musl 环境不适用。详见[Linux 设备验证](docs/local.md#linux-设备验证)。

## 实际验证范围

下表记录 FFmpeg 9.1（`v9.1-r1` 候选包）在当时测试环境中的结果。云端核心测试覆盖合成媒体与 [19 份公开样片](docs/samples.md)，Linux 另测两个无显卡容器。硬件实测单独统计。

| 平台 | 自动构建 | 云端核心测试 | 维护者本地实机 |
| --- | --- | --- | --- |
| Windows x64 | 通过 | 30/30 | 已验证，存在[已知异常](docs/known-issues.md) |
| Windows ARM64 | 通过 | 30/30 | 未验证 |
| macOS x64 | 通过 | 30/30 | 未验证 |
| macOS ARM64 | 通过 | 30/30 | 未验证 |
| Linux x64 | 通过 | 32/32 | 未验证 |
| Linux ARM64 | 通过 | 32/32 | 未验证 |

本地设备为 Windows 11 x64 笔记本，配备 Intel Core i7-13700H、Iris Xe 和 NVIDIA GeForce RTX 4070 Laptop。尚未覆盖其他平台实体设备、桌面显卡、AMD 显卡及更多驱动组合。手机原片回导与真实 HDR 显示效果需另行验证。

各正式版本的验收结果请按发行标签查阅对应的 `manifest.json`、构建提交和测试报告。

欢迎通过 [GitHub Issues](https://github.com/g1g122/ffmpeg-essentials/issues) 提交发行标签、平台、GPU 与驱动、最小复现命令及预期和实际结果。请隐去私人路径及元数据。

## 许可与再分发

本项目自编脚本、测试和文档采用 [MIT](LICENSE)，发行的 FFmpeg 与 FFprobe 采用 **GPL-3.0-or-later**，第三方组件保留原始许可。GPL 未要求自行编译。再分发时请保留 [NOTICE](NOTICE.md)、随包许可和对应源码获取方式，详见[许可与再分发说明](docs/licenses.md)。

This software is based in part on the work of the Independent JPEG Group.
