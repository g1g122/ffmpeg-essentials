# 维护手册

## 构建与发行序号

在公开仓库启用 Actions，订阅[失败通知](https://docs.github.com/en/actions/concepts/workflows-and-actions/notifications-for-workflow-runs)。建议启用[不可变发行](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases)，将 `release` 环境限制在默认分支。只有手动发布任务具备仓库写权限。

**Build Essentials** 每周一 UTC 03:27 检查官方正式版。`scripts/upstream.py` 按主版本、次版本和维护号比较正式源码链接，排除开发快照和候选版。自动检查跳过已发布版本、较旧分支和同一提交下仍有效的成功候选。推送与拉取请求只执行项目检查。

| 手动操作 | 参数 |
| --- | --- |
| 检查最新版本 | 保持默认值 |
| 重做最新版本 | 勾选 `rebuild` |
| 指定上游正式版或修复后重建 | `version` 填 `9.1` 等官方版本，`target` 选 `all`。`notes` 可填写面向用户的主要变化 |
| 单目标排错 | 选择具体 `target`，生成开发调试与兼容性验证用的预览包，不进入正式发布流程 |

发行标签为 `v<FFmpeg 官方版本>-r<发行序号>`。首次正式发行使用 `v9.1-r1`。同一官方版本再次正式发行使用 `v9.1-r2`，新官方版本从 `r1` 开始。序号只区分发行批次，项目及配置变化由 Git 提交追踪。使用官方原始源码，不应用自维护补丁。

序号按同一官方版本已公开的正式发行记录计算。开发、失败重试、候选、草稿、预发布和独立标签均不占号。候选由运行 ID、源码准备批次、提交和目标区分。若同名草稿、标签或发行已经存在，发布会中止，需核对冲突，禁止覆盖。历史分支的正式发行不会取代更新分支的最新版本。

## 构建输入与平台

| 位置 | 用途 |
| --- | --- |
| `scripts/plan.py`、`config/profile.json` | 运行器矩阵、编译开关、平台接口及 LLVM-MinGW 校验值 |
| `scripts/sources.py`、`config/dependencies.json` | 来源、版本、平台范围、SHA-256、许可和必需声明 |
| `scripts/bootstrap.py`、`scripts/compile.sh`、`scripts/build.sh` | 工具检查、环境准备及编译 |
| `scripts/verify.py`、`scripts/hardware.py`、`scripts/package.py` | 核心测试、硬件验证、归档及发布前复验 |

所有目标共用一次源码准备。FFmpeg 使用临时 GnuPG 目录校验签名、固定指纹及归档内的 `RELEASE`。密钥轮换需按[官方说明](https://ffmpeg.org/download.html#verify)核实并更新公钥和指纹。依赖首选 `url`，备用 `mirrors` 只接受同一哈希。`platform` 可指定系统、单个目标或列表，省略表示全部平台。

| 目标 | 编译与验证 |
| --- | --- |
| Windows | Ubuntu x64 使用固定 LLVM-MinGW UCRT 交叉编译，在对应架构 Windows 上原生验证。ARM64 的 Opus 保留 NEON，单独关闭其不适用的运行时检测 |
| macOS | Intel 与 Apple Silicon 分别原生编译和验证。Vorbis 采用 CMake 和静态 Ogg，避免旧 Darwin 链接参数 |
| Linux | 同架构 Ubuntu 22.04 容器内使用 GCC 12 和 Clang 14 编译，宿主机原生验证。检查 ELF 加载器、系统库、GLIBC 符号上限 2.35 和私有搜索路径，另在 Ubuntu 22.04 与 Debian 12 无显卡容器验证软件编解码 |

优先复用合格工具。缺少 CMake、Meson 或 Ninja 时安装校验过的预编译 wheel。Windows 工具链和 AMF 精简头文件缓存使用前复查摘要。CUDA 滤镜使用 Clang/LLVM。保持外部库自动发现关闭，禁止 Nonfree、CUDA-NVCC、libnpp、libfdk-aac 及 `-march=native` 等全局硬件约束。

## 依赖更新与许可审核

更新依赖时核对来源、哈希、构建选项、适用平台及[许可范围](licenses.md)。新增组件同步更新依赖表、`config/notice-rules.json`、构建脚本与测试。完整构建收集六目标并集，`build.json` 列出该目标实际输入。

`scripts/license_audit.py` 从已校验的归档提取顶层文档、独立文件头、汇编注释和指定内嵌声明。仅合并同一组件内字节相同的声明，保留来源路径及行号。组装和发布前从对应源码重新提取，对照 `config/license-review.json`、`licenses/AUDIT.json`、二进制包及许可归档。

| 状态 | 处理方式 |
| --- | --- |
| `passed` | 已审材料和范围匹配。源码版本、摘要或行号变化本身不触发重复确认 |
| `review` | 核对新增或移除的组件、声明及路径变化、构建输入或运行库系列变化。提示见 Actions Summary 和清单 |
| `missing` | 缺少必要文件、版权、授权或免责条款，或已审材料和归档不一致时阻止发行 |
| `not_applicable` | 当前目标不使用该组件或运行库由系统提供 |

有变化时使用含全部锁定归档和官方签名的本地目录生成对照材料。需要 Python 3.11+ 和 GnuPG。输出须为 `.work/` 下的新目录。

```sh
python scripts/license_audit.py .work/source/archives --version 9.1 --out .work/license-comparison
```

检查 `evidence/` 及 `proposed.json` 差异，确认后按项更新基线。运行库按实际 `build.json` 核对，已识别的同系列工具链补丁号和打包修订保留在记录中。命令不会改写基线。构建或验收代码更新后，用新提交重新生成候选。

## 核心验收

- `tests.json` 的 `status` 和 `checks` 对应核心测试。每个目标包含 3 项构建检查、16 项合成验证和 11 项[公开素材验证](samples.md)，Linux 另有两项容器验证。缺失、跳过或失败均阻止发行。
- 核对两项程序的架构、动态依赖、CPU 运行时检测、编译优化、必需接口和 x265 8/10 位编码。单个程序上限 150 MiB，同平台压缩包相对上次正式版增幅不得超过 30%。
- `counts.core` 与 `counts.coverage` 分开记录核心结果和覆盖限制。`optional` 保留设备明细与未覆盖场景。公开素材单独校验和下载，不进入发行包。

### 硬件异常与发布确认

硬件接口未编入时直接阻止发行。`hardware_summary.counts` 按[七类结果](local.md#硬件加速)统计全部操作，`groups` 汇总共用初始化失败及受影响的 ID。缺硬件、驱动或组件需具备明确证据，环境不满足可跳过。原因不明的调用失败保留为运行异常。

检查 `<目标>/tests.json` 中的阶段、命令、错误、测量结果和对照项。编码后验证 MP4 容器、编码、尺寸、帧数、软件解码与逐帧亮度，音频检查 PCM。输出异常优先排查，对照[已知问题](known-issues.md)复测，无法判断数据损坏范围时暂缓发布。

已执行失败和校验中断仍保留 `failed`。人工接受这些异常后，在原有发布步骤填写该候选 Summary 中的 `HW-` 确认码。环境跳过不需要确认码。变更候选或报告后须重新核对。

## Actions 产物与对应源码

单平台测试包尚未完成全部六个目标的正式发行验收，适用与正式包相同的开源许可。每份程序包的 `SOURCE.txt` 标明构建提交、运行 ID 和源码准备批次 `source_attempt`。同一标签可用于多个测试构建，请按实际下载的产物选择源码。

| [Actions 产物](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/download-workflow-artifacts) | 对应源码 | 申请保留期 |
| --- | --- | --- |
| `native-<目标>` 编译中间包 | `native.tar` 内附说明，使用同次运行的共享源码 | 最多 3 天 |
| `tested-<目标>` 平台测试包 | 平台包及报告目录均附说明，使用同次运行的共享源码 | 最多 7 天 |
| `source-<批次>` 和 `runtimes-<批次>` | 共享的原始源码、构建项目、许可材料和运行库源码 | 10 天 |
| `preview-<tag>` 单平台预览、`candidate-<tag>` 六平台候选 | 各自内含一份 `<前缀>-source.tar.xz`，与程序一同校验和过期 | 21 天 |

下载共享源码时，将两个产物解压，再从同一空目录依次执行 `tar -xf source.tar` 和 `tar -xf runtimes.tar`。未使用 Windows 运行库时第二个 tar 为空。核对 `source/release.json` 和 `source/dependencies.json` 与程序随附的两份文件一致。预览和候选直接使用随包源码与 `SHA256SUMS`，无需等待发布。

`prepare` 每次执行都生成独立的源码产物。仅[重跑失败任务](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)时沿用原来的产物 ID。`scripts/artifacts.py` 在上传中间包和测试包前核对两个源码产物的运行、提交、批次和[实际到期时间](https://docs.github.com/en/rest/actions/artifacts#get-an-artifact)，按较早的期限缩短保留天数，并预留 6 小时上传余量。无法确认匹配或不足一个完整保留日时停止上传。不要单独提前删除仍有程序包引用的共享源码。

## 审核与发布

1. 核对运行 ID、源码准备批次、提交、标签、六个目标以及 `candidate-<tag>` 的 `manifest.json` 和 `RELEASE.md`。Summary 列出共享源码下载入口、许可变化、硬件诊断和确认码。仅将面向使用者的信息写入 `notes`。
2. 遇到网络故障或 `No runner assigned`，查看任务注释，重跑对应任务和下游步骤。公开样片和错误报告保留 7 天。依赖产物过期或剩余期限不足时，从 `prepare` 重新构建。
3. 在默认分支手动运行 **Publish reviewed release**。填写 `build_run`、`tag`，仅在有硬件失败时填写 `hardware_review`。发布任务核对工作流、提交、附件、许可及测试证据，只接受同一提交的成功完整构建。
4. 发布脚本先创建草稿并校验上传文件的名称、大小与 SHA-256。创建草稿前和公开前均复查发行序号与冲突。中断后先检查保留的草稿。正式发行、标签及对应源码长期保留。

## 正式附件

统一前缀为 `ffmpeg-<官方版本>-r<发行序号>`。每次发行共 12 个附件。

| 文件 | 内容 |
| --- | --- |
| 六份 `<前缀>-<目标>.zip` 或 `.tar.xz` | 两个程序、构建和测试资料、声明、依赖及对应源码链接 |
| `<前缀>-source.tar.xz` | 签名、原始归档、构建项目快照与许可材料 |
| `<前缀>-licenses.zip` | 与各包 `licenses/` 一致的许可、声明和索引 |
| `<前缀>-reports.tar.xz` | 各平台编译配置、工具版本、测试明细及日志 |
| `manifest.json` | 标签、提交、运行 ID、源码准备批次、依赖、目标映射、正式归档 URL、大小及摘要 |
| `RELEASE.md`、`SHA256SUMS` | 发行说明及其余 11 个附件的校验值 |

## 验证与历史重建

本地维护只需常规编辑器和 Git。开发测试使用 Python 3.11 或更高版本的标准库。以下离线测试不下载依赖，也不会使用真实 GitHub 服务。

```sh
python -m unittest discover -s tests -v
```

以下两条命令分别检查当前正式版本、下载并验证指定版本。第二条需要 GnuPG。

```sh
python scripts/upstream.py
python scripts/upstream.py --version 9.1 --destination .work/upstream
```

正式版本的原始输入可以脱离上游网站重新使用。在空目录下载同一发行的全部附件后，以下以 Ubuntu x64 和 9.1-r1 为例。需要 Python、GnuPG、Docker 和系统的 tar、xz、binutils。请使用不含空格的工作路径。

```sh
sha256sum -c SHA256SUMS
mkdir source
tar -xf ffmpeg-9.1-r1-source.tar.xz --strip-components=1 -C source
cp -R source/project/. .
python3 scripts/upstream.py --offline --version 9.1 --destination source/archives
bash scripts/compile.sh linux-x64
python3 scripts/samples.py fetch --out samples
python3 scripts/verify.py --bin bin --target linux-x64 --version 9.1 --out reports --samples samples --hardware
```

公开测试数据独立下载，也可以将已保存且哈希相符的同一批文件放入 `samples/`。Windows 应将编译结果移到相应的 Windows 主机后执行测试。自备编译环境时可直接执行 `bash scripts/build.sh <目标>`。工具链安装仍可能需要联网，Windows 工具链可预先放到 `toolchain/llvm-mingw.tar.xz`。还原同一份源码和配置不保证跨日期、SDK 或编译器的逐字节复现。保留最初发布的附件与校验值。
