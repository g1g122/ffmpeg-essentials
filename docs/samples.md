# 公开测试素材

[清单](../config/samples.json)固定 19 个文件，共 5,876,294 字节。每条记录给出来源编号、下载地址、大小、SHA-256、测试项和预期结果。来源编号对应同一清单内的作者、许可及出处。项目仅保留清单与测试代码，素材文件留在临时测试目录，二进制包和对应源码包均不包含素材。

| 来源及许可依据 | 用途 |
| --- | --- |
| [scikit-image 的 SpaceX 发射照片](https://scikit-image.org/docs/stable/api/skimage.data.html#skimage.data.rocket)，公共领域 | JPEG 实拍照片，奇数高度 |
| [Google WebP 图库中的 Yellow Rose 3](https://developers.google.com/speed/webp/gallery2)，Jon Sullivan，公共领域 | 带透明通道的 PNG 和无损 WebP，分别检查完整像素 |
| [heic.fyi 的测试图卡及许可](https://heic.fyi/heic-sample-files)，[原始校验清单](https://heic.fyi/samples/manifest.json)，CC0 1.0 | HEIC/HEIF 网格、方向、连拍、序列、EXIF、PQ、AVIF、截断和错误扩展名 |
| [loremfile.dev](https://loremfile.dev/)，CC0 1.0 | [60 fps H.264/AAC](https://loremfile.dev/mp4/)、[VP9/Opus](https://loremfile.dev/webm/)、[MP3 左右声道](https://loremfile.dev/mp3/)、[Ogg 封装的 FLAC 与含封面的 Vorbis](https://loremfile.dev/ogg/index.json) |

## 获取与验收

在仓库根目录运行 `python scripts/samples.py fetch --out .work/samples`。首次下载和复用缓存均校验大小及 SHA-256。任一必需素材缺失、内容变化或许可信息不完整都会阻断验收。`tests.json` 的 `public.*` 项对应清单中的 `check`，具体命令见 `verify.log`。

| 范围 | 通过条件 |
| --- | --- |
| 画面 | 核对编码、尺寸、帧数和原生像素 SHA-256。网格检查完整拼接结果，连拍检查默认主图 |
| 方向与元数据 | 核对显示矩阵、旋转和镜像后的像素、EXIF 时间、GPS、海拔及 10 位 PQ 色彩与亮度参数 |
| 音频 | 按原始采样率和声道解码 16 位 PCM，核对总样本数、逐声道频率及幅度。Vorbis 另查标题和封面 |
| 异常输入 | 截断 HEIC 需按预期报错，崩溃或错误类型不符均失败。扩展名错误的 JPEG 需正确识别和解码 |

图卡中的 GPS 为虚构坐标，音频为测试纯音。真实手机厂商扩展、相册回导和 HDR 显示需另行验证。

## 维护样片预期

像素验证禁用自动格式转换，JPEG 固定整数 IDCT。静态图比对 `framehash` 的 SHA-256。视频按显示顺序拼接每帧的小写十六进制摘要，再对 ASCII 文本求 SHA-256。多路画面按视频流顺序排列。

预期值独立于[本地版本对比](local.md#版本对比)。出现差异时先核对素材和许可，再用默认设置与 `-cpuflags 0` 对照各架构输出。测试不会自动改写预期。
