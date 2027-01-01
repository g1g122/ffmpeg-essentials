# 已知兼容性问题

以下问题使用公开和合成素材在 FFmpeg 9.1 的 `v9.1-r1` Windows x64 候选包上复现。测试设备为 Windows 11 x64 笔记本（系统构建 26300），配备 Intel Core i7-13700H、Iris Xe（驱动 32.0.101.6790）及 NVIDIA GeForce RTX 4070 Laptop（驱动 596.36）。

异常和替代方式的验证结果仅适用于上述版本、环境及下列参数。后续版本请查看相应发行标签下的测试报告。

## Media Foundation AV1

> [!WARNING]
> 使用 `-c:v av1_mf -hw_encoding 1` 写入 MP4 时，Intel Media Foundation 编码组件可能返回成功，但生成的 MP4 无法读取。**请保留原片，写入新文件并验证输出。**

720p、1080p 及显式 CBR 测试均出现 `moov atom not found`。独立检查发现组件交付的数据带 IVF 文件头，而直接生成的 MP4 中 `mdat` 长度超过文件总长度。该机已验证 `libaom-av1`、`av1_nvenc` 可用。Media Foundation 的 H.264 和 HEVC 也已通过本机回读。

可用以下命令核对编码、尺寸、帧数和可解码性，再检查画面内容。

```sh
ffprobe -v error -select_streams v:0 -count_frames -show_entries stream=codec_name,width,height,nb_read_frames -of json output.mp4
ffmpeg -v error -xerror -abort_on empty_output -hwaccel none -i output.mp4 -map 0:v:0 -f null -
```

## D3D11 缩放

Intel 与 NVIDIA 的 D3D11VA 解码均通过。硬解后缩放和软件解码后上传两条路径使用 `scale_d3d11` 均出现 `Could not create the texture (80070057)`，失败点在输出纹理分配。

该机可选两卡的 `scale_d3d12`、Intel 的 `scale_qsv`、NVIDIA 的 `scale_cuda` 或 CPU 的 `scale`。请同时匹配设备、帧类型及像素格式。

## Intel QSV 编码

Iris Xe 使用 `format=nv12,hwupload=extra_hw_frames=64` 时，在编码前分配 D3D11 纹理失败，多个较小的正值也有相同表现。`format=nv12,hwupload` 自动分配、直接输入 NV12 和 QSV 硬解直连硬编均通过。可省略 `extra_hw_frames`，显式设为 `0` 的表现有差异。

## NVIDIA D3D12 编码

RTX 4070 Laptop 使用默认 B 帧配置时，`h264_d3d12va` 和 `hevc_d3d12va` 在 720p 和 1080p 下编码失败。对这两项单独使用 `-bf 0` 可通过回读，也可选 `h264_nvenc` 或 `hevc_nvenc`。Intel 核显在 720p 下通过默认参数测试。

`av1_d3d12va` 在 Intel 上找不到匹配的码率控制模式，在 NVIDIA 上请求的配置被拒绝。`-bf 0` 仅验证了 H.264 和 HEVC，AV1 可选用前述已验证的编码器。

## 复测与反馈

项目保留 FFmpeg 的默认行为。[本地验证](local.md#windows-双显卡复测)中的适配器编号只影响 D3D11 和 D3D12。其他接口各自选择设备。请在 [GitHub Issues](https://github.com/g1g122/ffmpeg-essentials/issues) 提供脱敏的版本、设备、驱动、命令和回读结果。
