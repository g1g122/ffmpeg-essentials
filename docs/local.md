# 本地媒体与设备验证

使用 Python 3.11+ 和解压后的发行包离线测试。可单独指定 FFmpeg 与 FFprobe 做诊断。版本对比须使用本项目正式发行的稳定包作基线。本地测试独立于云端验收。

## 运行与隐私

在项目根目录运行。下例使用 Windows 路径，macOS 和 Linux 请替换为本机路径。首次检查无需基线。

```powershell
python scripts/local.py --bin "D:\Tools\essentials\bin" --media "D:\MediaLab\originals" --out "D:\MediaLab\results\first" --clips --hardware
```

| 参数 | 说明 |
| --- | --- |
| `--bin`、`--version` | 指向两个程序所在目录。完整包会核对版本、平台和程序摘要。可用 `--version v9.1-r1` 限定发行标签，独立程序用其版本字符串 |
| `--media` | 递归识别常用扩展名和部分文件头。跳过点开头的条目、符号链接及 Windows 重解析点 |
| `--out` | 每次使用独立新目录，与原片及程序目录分开。仓库内仅允许写入 `.work/` |
| `--clips` | 除 PNG 预览外，将视频及首条音轨、纯音频或动态照片片段开头最多 3 秒转为 H.264/AAC 或 AAC 并回读。可在支持相应格式的浏览器内播放 |
| `--timeout` | 单条媒体命令默认限时 300 秒，长视频可提高。设备测试单条命令限时 30 秒 |
| `--hardware` | 使用合成短片和测试音实测硬件。私人素材不参与硬件探测 |
| `--expect`、`--baseline` | 分别指定预期文件和稳定版报告，见下文 |

原片只读。工具仅允许本地 `file` 协议和指定解复用器，不打开网络播放列表，不在 GitHub Actions 运行。临时目录在结果目录旁创建并自动清理。请使用可信程序和本地非同步磁盘。

**报告及预览可能包含位置、时间、文件名、配对标识和私人画面。** 保留整个输出目录供本地查看，勿公开上传。

## 结果判读

打开 `index.html` 检查预览、基线差异和设备诊断。`report.json` 的 `checks` 保留逐项结果和错误信息，`counts` 按媒体、配对、对比、覆盖范围及人工复核分列。预览位于 `previews/`。

- 通过表示满足本项预期，包括按预期拒绝损坏文件。工具会严格解码，检查非空输出、完整尺寸、帧数、时间间隔和音频样本。多图和多轨记录见 `actual.decoded`。
- 解码或预期校验出错记为失败。未满足执行或比对条件记为跳过，缺少样片或配对组件记为未覆盖。解码通过的文件仍可能需要人工核对方向、色彩和音轨。
- 退出码 `0` 表示识别到素材且没有失败项，`1` 表示有失败项或未识别到素材，`2` 表示参数或启动错误。

### 硬件加速

`hardware_summary.counts` 按操作统计，`groups` 合并同一设备初始化或参考片异常造成的关联记录，保留所有受影响的测试 ID。HTML 将输出异常置顶。逐项展开可查看编译支持、设备状态、阶段、参数对照和测量指标。

| 分类 | 依据 |
| --- | --- |
| 通过 | 操作成功且输出符合预期 |
| 环境不满足 | 明确缺少硬件、驱动或运行组件 |
| 设备能力不支持 | 设备明确拒绝所请求的规格或功能 |
| 运行异常 | 调用失败，缺乏更明确的归因 |
| 参数兼容性问题 | 同一设备的配对测试中，仅特定参数组合失败 |
| 输出异常 | 文件损坏、无法回读或内容不符。保留原片，核对输出后再使用 |
| 未验证 | 本次未启用或未完成验证。必要接口未编入和校验过程故障仍保留失败记录 |

常规视频用 320×240 的 5 帧短片，AV1 和 D3D12 编码用 1280×720 的 12 帧短片。编码后检查 MP4 的编码、尺寸、帧数，再用 CPU 完整解码。视频每帧亮度平均绝对误差上限为 12/255。AudioToolbox 检查 AAC 往返和波形。对照通过不会覆盖原始失败或改变调用参数。

## Windows 双显卡复测

在 `--hardware` 后加 `--d3d-adapter 0`，换新输出目录后再用 `--d3d-adapter 1`。编号按本机 DXGI 枚举确定。请核对报告中的设备名称，无法确认所选设备时记录校验失败。此选项仅影响 D3D11 和 D3D12，省略时沿用 FFmpeg 默认选择。

| 接口 | 对照项 |
| --- | --- |
| Media Foundation | 分开检查 H.264 与 AV1，编码返回 0 后仍回读 MP4 |
| D3D11 | 解码、硬解后缩放、软件解码上传后缩放 |
| QSV | 基础编码自动分配帧池，`encode_pool64` 固定 `extra_hw_frames=64` |
| D3D12 | H.264 和 HEVC 各测默认设置与 `-bf 0`，另测 AV1 |

实测环境、已知异常及可选处理方式见[已知兼容性问题](known-issues.md)。

## Linux 设备验证

测试无需 Docker。请在能访问设备的会话中运行。多显卡环境的结果只代表本次实际选择的设备。

| 接口 | 运行条件 |
| --- | --- |
| VA-API | VA 驱动及可读写的 `/dev/dri/renderD*`。通过 DRM 初始化，非标准目录可用 `LIBVA_DRIVERS_PATH` 指向可信驱动 |
| QSV | 仅 x64，需 Intel GPU、VA 驱动和 Intel 媒体实现 |
| NVIDIA | 按操作需 `libcuda.so.1`、`libnvidia-encode.so.1` 或 `libnvcuvid.so.1`。ARM64 设备需提供兼容 API |
| V4L2 M2M | 需可访问且支持 H.264 编码或解码的设备节点 |

## 版本对比

保留完整包中的 `release.json`、`build.json`、`features.json` 和 `tests.json`。先用稳定包生成报告，再对新包或单平台候选运行同一组样片，追加 `--baseline "D:\MediaLab\results\stable"`。基线可指向目录或 `report.json`，建议两次使用相同的 `--clips` 和设备设置。

基线须来自同一仓库和平台的完整六目标正式发行。工具核对程序摘要、核心验收记录、标签、提交和已知运行 ID。新包的 `stable_builds` 须包含该发行。首次正式发布前只做单次验证。

- 按原片 SHA-256 匹配，文件改名不影响结果。原先通过的媒体或硬件操作本次失败时标记回归。
- 对比像素格式、位深、Profile、Level、色彩、尺寸、宽高比、方向、时间信息、各轨道及动态片段、逐帧解码与预览摘要。字段变化或缺失列为待人工确认。HTML 并排展示，JSON 见 `changes`。
- `--slowdown 1.25` 在解码时间增加超过 25% 且超过 50 毫秒时提示复测。建议在同一设备重复确认。

## 指定预期

`--expect "D:\MediaLab\expected.private.json"` 读取 UTF-8 JSON。键为使用 `/` 的相对路径，值取自 `actual`。对象逐项核对指定字段，数组整体匹配。显式预期不符记为失败。

```json
{
  "heic/grid.heic": {"tiles": 48, "width": 4032, "height": 3024, "frames": 1},
  "camera/4k.mp4": {"video_codec": "hevc", "profile": "Main 10", "pix_fmt": "yuv420p10le", "bit_depth": 10, "sample_aspect_ratio": "1:1", "width": 3840},
  "camera/hdr.mov": {"transfer": "arib-std-b67", "tags": {"creation_time": "2025-01-01T00:00:00.000000Z"}},
  "phone/motion.jpg": {"motion": {"video_codec": "h264", "frames": 5}},
  "invalid/truncated.heic": {"reject": true}
}
```

`source_sha256` 指定原件摘要，`decoded_sha256` 指定逐帧摘要清单的哈希，`preview_sha256` 指定 PNG 摘要。`reject` 只接受媒体拒绝错误，超时或命令失败仍会报告。

## 图片与 HDR

HEIC 网格按主图组拼接并核对裁边后尺寸。手动处理时先查组号，以下假设主图为第 0 组。

```sh
ffprobe -v error -show_streams -show_stream_groups -of json grid.heic
ffmpeg -n -i grid.heic -filter_complex "[0:g:0]scale=256:-1[p]" -map "[p]" -frames:v 1 -update 1 thumb.png
```

BT.2020 非恒定亮度、PQ 或 HLG 的 SDR 预览示例按 1000 nit 峰值和 100 nit 参考白映射。请对照原片复核峰值、色彩和亮度，尤其是带 ICC、增益图或不完整标记的文件。

```sh
ffmpeg -n -i hdr.mov -vf "zscale=transfer=linear:npl=100,format=gbrpf32le,zscale=primaries=bt709,tonemap=tonemap=hable:peak=10:desat=0,zscale=transfer=bt709:matrix=bt709:range=limited,format=yuv420p,sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL" -frames:v 1 -update 1 sdr.png
```

- 杜比视界仅对标记一致的 8.1 或 8.4 兼容基础层应用映射。未验证 Profile 5/7、RPU 动态映射、双层重建或杜比视界输出。参见 [Dolby 配置说明](https://professionalsupport.dolby.com/s/article/Dolby-Vision-Encoding-of-mezzanine-assets)及 [Apple HDR 元数据说明](https://developer.apple.com/documentation/technotes/tn3145-hdr-video-metadata)。
- Apple 实况照片核对 JPEG/HEIC 的 MakerNote 0x0011 与 MOV 的 `com.apple.quicktime.content.identifier`。未验证定时静态帧标记、相册导入和编辑后回写。
- [Android 动态照片](https://developer.android.com/media/platform/motion-photo-format)按 XMP 目录或 `MicroVideoOffset` 提取尾部 MP4/MOV，HEIF/AVIF 还需匹配 `mpvd`。限制为 8 MiB 元数据和 512 MiB 嵌入视频，私有封装可能只识别静态部分。
