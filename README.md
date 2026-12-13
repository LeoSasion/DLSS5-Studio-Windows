# DLSS Studio

面向 Windows 的本地 DLSS 图片与视频增强工作台，提供中文界面、深浅主题和无边框独立窗口。

**[v1.5.0-preview.10 Windows x64 更新包](https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/tag/v1.5.0-preview.10)** · [正式版 v1.4.0](https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/tag/v1.4.0)

## 快速使用

1. 首次使用预览版，请按下方步骤将更新包安装到新解压的 v1.4.0 完整包。只使用正式版时，直接解压 v1.4.0 即可。
2. 双击 `DLSS Studio.exe`。包内提供 Python、依赖、FFmpeg 和处理引擎。Windows 10/11 x64 需要兼容的 NVIDIA 显卡和驱动。独立窗口使用 Microsoft WebView2，缺少时可通过包内引导程序安装。
3. 选取图片或视频，设置输出分辨率、画面风格和增强强度。处理完成后选择分割或并排查看结果，点击“下载结果”保存。

**本次预览版**新增暂停调参预览、双路播放诊断、低分辨率边缘重建、烧录字幕保护与 PNG 序列导出。支持在右上角齿轮的“偏好设置”里将功能区放在右方或下方。切换布局时保留当前素材、参数和播放位置。NR 运行库保持 **310.9.16.0**。

[右方布局实测](docs/desktop.png) · [下方布局实测](docs/desktop-light.png) · [界面验收记录](design-qa.md)

### 安装 Windows 预览版

1. 将 [v1.4.0 Windows x64 完整包](https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/download/v1.4.0/DLSS-Studio-Windows-x64.zip) 解压到一个新的可写目录。已有预览版的用户也请从新的 v1.4.0 副本开始，保留原目录。
2. 在 [预览版发布页](https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/tag/v1.5.0-preview.10) 下载 `DLSS-Studio-v1.5.0-preview.10-Update.zip`，校验 SHA-256 后解压到刚准备的新目录，使 `apply-preview.py` 与 `DLSS Studio.exe` 同级。
3. 先关闭工作台，在该目录打开 PowerShell，运行以下命令。更新程序会先下载并校验固定版本的 FFmpeg，再应用预览文件。安装完成后，双击 `DLSS Studio.exe`。

   ```powershell
   .\runtime\python.exe .\apply-preview.py
   ```

**旧断点兼容性。** 本版更新了引擎及处理脚本。已完成的文件仍可在旧目录中使用，旧任务的分段和预测缓存可能需要重新计算。建议在旧安装中完成在途任务，保留旧目录和成片，并在新目录安装预览版。

如果更新提示文件被占用，关闭工作台后在同一目录重新运行更新命令即可。

若自动下载失败，从[固定 FFmpeg 构建](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-04-30-13-44)手动下载同名 ZIP，再运行以下命令。将示例路径换成文件的实际位置。

```powershell
.\runtime\python.exe .\apply-preview.py --ffmpeg-archive 'D:\Downloads\ffmpeg-N-124278-gcc3ca17127-win64-lgpl.zip'
```

## 使用 NVIDIA 超分和补帧

更新后的便携版可直接运行原有增强和视频导出。**Maxine VSR/VFG 和 FRUC 运行组件需单独准备，更新包不包含它们。** 已具备兼容驱动时，添加 Maxine 无需另装 Python 或修改系统环境变量。

1. 关闭工作台，从 [NVIDIA VFX 官方索引](https://pypi.nvidia.com/nvidia-vfx/) 下载 `nvidia_vfx-0.2.0.0-cp310-cp310-win_amd64.whl`。从 PyPI 下载 [CuPy CUDA 12 13.6.0](https://pypi.org/project/cupy-cuda12x/13.6.0/#files) 的 `cupy_cuda12x-13.6.0-cp310-cp310-win_amd64.whl` 和 [fastrlock 0.8.3](https://pypi.org/project/fastrlock/0.8.3/#files) 的 `fastrlock-0.8.3-cp310-cp310-win_amd64.whl`。
2. 将三个 `.whl` 放在解压后的预览包根目录（与 `DLSS Studio.exe` 同级），在这个目录打开 PowerShell，用包内 Python 解压：

   ```powershell
   .\runtime\python.exe -m zipfile -e .\nvidia_vfx-0.2.0.0-cp310-cp310-win_amd64.whl .\app\out\nvidia-vfx
   .\runtime\python.exe -m zipfile -e .\cupy_cuda12x-13.6.0-cp310-cp310-win_amd64.whl .\app\out\nvidia-vfx
   .\runtime\python.exe -m zipfile -e .\fastrlock-0.8.3-cp310-cp310-win_amd64.whl .\app\out\nvidia-vfx
   ```

3. 重新打开工作台。**超分：** 上传 SDR 视频，选择比源片更大的输出尺寸，例如 720p → 1080p；素材匹配时会自动启用 VSR High，无需单独勾选。原尺寸、缩小及不适用的素材沿用原流程。任务日志会标明使用的超分方式。
4. **补帧：** 在视频设置的「媒体与时间」勾选「补帧 ×2」，再点「开始处理」。默认关闭。支持的 SDR 恒定帧率视频可从 24 fps → 48 fps 或 30 fps → 60 fps，片长和音轨时间线不变。缺少补帧组件时开关不可用；素材不适用时保留原帧率，并在任务详情提示。补帧会增加处理时间和临时磁盘占用。

| 显卡 | 超分 | 补帧 ×2 与验证状态 |
| --- | --- | --- |
| RTX 50 | Maxine VSR High | Maxine VFG High；已在 RTX PRO 6000 Blackwell、驱动 591.86 验证 1080p / 4K SDR 短样片导出 |
| RTX 40 | Maxine VSR High | Maxine VFG High；有官方硬件支持，尚未进行本项目的 RTX 40 实机验证 |
| RTX 30 | Maxine VSR High 路径；尚未实机验证 | FRUC 开发预览，需另取官方 Optical Flow SDK 5.0.7 构建；**尚未用官方 SDK 构建或在 RTX 30 实机验证**。不支持把 VFG 当作 RTX 30 的备用方案 |

HDR 和可变帧率没有纳入本轮补帧预览。RTX 30 的 FRUC 开发配置见[本地构建说明](packaging/README-nvidia-video.md)。

### v1.5.0-preview.10 多层视频显存直传

原尺寸处理 2–5 层视频时，工作台会根据配方、缓存大小和可用显存选择处理方式。显存直传让各层共享 GPU 资源，每一层仍独立推理。层间保留 16 位精度，省去逐层写入和读回整段原始帧。断点续作的无损分段仍占磁盘，处理长片前请检查剩余空间。

在 RTX PRO 6000 Blackwell 96 GB 上用 [FFmpeg 的 4K PQ 样片](https://samples.ffmpeg.org/4khdr/) PE2_Leopard_4K.mkv 测试五层混合尺度配方。101 帧完整导出从 123.17 秒降至 57.90 秒，工作目录峰值从 12.48 GiB 降至 3.09 GiB，整卡显存占用相对空闲时增加约 7.60 GiB，旧版增加约 2.36 GiB。两版成片 SHA-256 相同。结果仅供该设备、片段和设置参考。

### v1.5.0-preview.9 多层配方

在“画面风格”旁打开“多层配方”，选一个配方直接套用，或点“逐层调整”。每一层都处理上一层的输出，整条链只调整一次输出尺寸。先拿单帧检查肤色、细线和字幕，再处理一段有运动的片段观察闪烁。

- 可以添加、复制、移动、移除各层，分别设置 A/B/C 模型偏好、风格、50% / 75% / 100% 推理比例、局部结构、色调、融合与保护。命名后点“应用配方”可保存到“我的设置”。任务按实际参数记录，改名或修改配方不会改变已有任务。
- “时序稳定”只用于视频。光流可视化与串联互斥。串联关闭暂停画面上的近似预览，修改后请重新处理。点“回到普通单层”保留第一层控制值并恢复默认模型选择。
- 视频多层以 16 位 RGBA 逐段传递，层间不压缩。请预留临时磁盘空间，长片建议先处理选区。图片层间使用浮点数据。层数越多，越容易放大噪点、字幕光晕和帧间变化。
- 模型偏好是对运行库的请求。本机 310.9.16.0 的测试中，B/C 可能得到相同结果。保留原片对比后再选择。

**配方来源**

[社区色调讨论](https://www.reddit.com/r/DLSS/comments/1y2pfaa/dlss_5_how_do_you_get_the_best_image_quality/)提供了单层局部色调 50% 和双层色调 0% → 50%、皮肤细节归零两种做法。A → C 人物实验把混用模型的建议与双层参数组合。自然 → 电影采用 [Nexus 指南](https://github.com/williamstosh/DLSS5-NR-Nexus/blob/main/docs/USER_GUIDE.md)中的 A 自然接 B 电影，省略游戏后处理。三层强效采用 [dlss5-video-player](https://github.com/2600th/dlss5-video-player/blob/main/docs/USAGE.md) 的局部色调 200%、局部结构 150% 和三次串联。帖子未指定的参数由 Studio 补齐。

多尺度细节、四层混合、五层渐弱和五层自然由 Studio 设计，参考 [ComfyUI 的多次推理](https://github.com/aiplatforms-ru/ComfyUI-DLSS5-Neural-Rendering#inputs-and-video-behavior)和 [dlssnr-filter 的边缘重建](https://github.com/CyanKe/dlssnr-filter/commit/0c5721519ec11023e4e921353a733111a4ff9436)。

### v1.5.0-preview.8 流畅对比与边缘重建

- 双视频对比会记录两路帧间隔、缓冲和丢帧。持续卡顿且结果尺寸超过 720p 时，可在本机生成较小的播放副本。暂停后恢复原结果预览。偏好设置可关闭自动切换。
- 在已完成的 SDR 结果上暂停，调整效果融合、色彩融合、肤色及高光保护，即可查看当前画面的近似效果。重新处理后才会更新下载文件。预览使用显示图像，已被遮挡或压缩的细节可能无法恢复。
- 高级设置新增可选的低分辨率边缘重建，适用于 50% 和 75% SDR 推理。运动与时序新增烧录字幕保护，主要面向画面下方的浅色高对比字幕。默认关闭，独立字幕轨不受影响。
- 点击复制按钮或按 Ctrl+Shift+C，可复制原画、已生成结果、分割或并排对比。复制的是显示用画面，HDR 母版请使用下载结果。
- 视频导出设置支持从已完成的成片生成 PNG 序列 ZIP，含逐帧时间戳清单。可取消、校验并补写。SDR 可用 8 位或 16 位，PQ/HLG 使用 16 位。序列不包含音频。
- “我的设置”增加人像、电影、动画配方。高级设置按显卡和处理阶段估算显存，提示只作参考。

### v1.5.0-preview.7 双布局工作台

- 右方布局默认分割，下方布局默认并排，两种模式都能手动切换。点击当前缩放比例回到 100%，点击“适应”查看完整画面。
- 在下方布局点击滑杆图标打开更多设置。小窗口用“增强设置”展开面板，桌面窄窗口可在偏好设置里切换主题。
- 视频时间轴显示缩略图和选区。可用播放键两侧的按钮逐帧查看，或点击“单帧测试”检查增强效果。恢复播放或拖动时间轴后返回视频。
- 增强视频预览加载失败时，工作台回到原片并保留下载入口。布局、字号和对比方式的变化不影响导出画质。

### v1.5.0-preview.6 播放与工作台

- 播放中切到对比时，原片继续走时。增强视频先定位，再微调速度跟随原片。手动暂停后按帧时间精确对齐。
- 快速切换素材、恢复播放或切换视图时，忽略过期的帧表和历史请求。常规 4:2:0 素材保留原有分辨率。对部分不易直接播放的 4:2:2、4:4:4 视频生成显示预览，下载保留原有输出。
- 任务进度按需查询，清理预览保留未归属目录。详情见[工作台说明](docs/workbench-iteration.md)和[性能回归记录](docs/performance.md)。

### v1.5.0-preview.5 单层连续预览与重新导出

在 RTX PRO 6000 Blackwell（驱动 591.86）上，分别用 preview.4 和 preview.5 源码处理同一批五段 1280×720 短片，每段 100 帧。每版各跑 15 次工作台任务，均按原尺寸单层处理并导出 FFV1。短预览和重新导出均调整了细节、色彩和时序稳定度。下表取五段素材的中位数，箭头前后依次为 preview.4 和 preview.5。

| 工作台任务 | 任务总耗时（秒） | 引擎初始化（毫秒） | 整卡峰值显存增量（MiB） |
| --- | ---: | ---: | ---: |
| 首次导出 100 帧 | 18.766 → 18.187 | 1,443 → 1,511 | 674 → 770 |
| 从同一起点缩短预览至 60 帧 | **8.843 → 6.625** | **1,405 → 304** | 605 → 605 |
| 调整自定义参数后重新导出 100 帧 | **11.781 → 10.797** | 358 → 325 | 604 → 764 |

**首次导出的初始化没有提速**，仍需加载模型。连续预览的任务总耗时缩短约 25%，五次均复用了全部 60 帧预测。自定义重新导出在两版中都能复用全部 100 帧预测，本次耗时缩短约 8%。

**逐帧对照**覆盖 1,300 对解码帧。每帧的 SHA-256、PTS 和帧时长全部一致。固定 48 kHz 测试音轨的解码 SHA-256、音频包 PTS 和时长也全部一致。

整卡显存增量以请求前为基准，每 50 毫秒采样一次，包含桌面和编码进程。另用 Windows 进程计数器复核同一段素材。48 帧短预览的引擎专用显存峰值从 606 降到 207 MiB，相关进程合计峰值从 607 到 606 MiB。100 帧重新导出的引擎峰值两版均为 207 MiB，相关进程合计峰值两版均约 606 MiB。

本轮跳过长片和 RTX 30/40 实机测试。RTX 30 的 FRUC 仍属开发预览，尚未用官方 SDK 构建或实测。

### v1.5.0-preview.4：4K 转 1080p 补帧实测

在 RTX PRO 6000 Blackwell（驱动 591.86）上，用同一条 **12 秒 SDR 样片**从 3840×2160、24 fps 导出到 1920×1080、48 fps。两版均使用 VFG High 和 NVENC AV1 10-bit，从全新任务开始。下表是同机单次对照，磁盘按工作目录文件大小采样，与成片大小无关。

| 指标 | preview.3 | preview.4 | 减少 |
| --- | ---: | ---: | ---: |
| 工作目录占用峰值 | 11.60 GiB | 5.99 GiB | 48.3% |
| 导出总耗时 | 288.4 秒 | 208.1 秒 | 27.8% |

全部 **576 帧解码画面哈希、逐帧 PTS 和帧时长**均一致；解码音频哈希及 AAC 包的 PTS、DTS、时长和数据哈希也一致。两个版本的音频和视频时长均为 **12.000 秒**。 实际发布更新包另行安装复跑，峰值仍为 **5.99 GiB**、总耗时 **228.5 秒**，逐帧与音轨对照同样通过。

当 SDR 素材符合恒定帧率、启用 VFG 且输出宽高都缩小时，程序以目标分辨率保存可见帧，并保留原分辨率的接缝预测帧。续跑或重新导出时，同一次操作只对身份未变的文件做一次完整 SHA-256；文件变化或重启后仍重新校验。VFG 本身未改动，没有新增开关。**未做长片压力测试，RTX 30 / 40 尚未实机验证。**

### v1.5.0-preview.3：暂停、续跑与磁盘空间

修复了中文安装目录下部分视频无法上传的问题。

- 使用原有「暂停 / 继续」。已校验的增强和 VFG 补帧片段会复用；最终编码中暂停后，继续时从头编码成片，增强和补帧无需重做。RTX 30 的 FRUC 未开放补帧途中分段续跑。
- 成片盘空间不足时，任务会提示输出目录，清理未完成的成片并保留已完成片段；释放空间后点「继续」。磁盘写满不会触发 CPU 编码回退。
- 在 RTX PRO 6000 Blackwell 上验证了 1080p、4.004 秒硬切样片的最终编码暂停与续跑。成片为 240 帧（60000/1001 fps），音视频均为 4.004 秒，解码画面和音频哈希与连续导出对照一致。磁盘写满用受控测试验证，未做长片压力测试，RTX 30 / 40 尚未实机验证。

### v1.5.0-preview.2：4K 转 1080p 补帧实测

在 RTX PRO 6000 Blackwell Workstation Edition（驱动 591.86）上，使用同一段 **1 秒 SDR 样片**，从 3840×2160、24 fps 导出到 1920×1080、48 fps，两版均使用 VFG High 和 NVENC AV1 10-bit。以下为单次短样片对比，不代表长视频的耗时。

| 耗时 | preview.1 | preview.2 | 耗时减少 |
| --- | ---: | ---: | ---: |
| VFG 补帧阶段 | 76.187 秒 | 22.000 秒 | 71.1% |
| 整个导出任务 | 130.063 秒 | 68.437 秒 | 47.4% |

输出实测为 48 帧，音视频均从 0 开始、时长均为 1 秒；两版输出的解码音频 SHA-256 相同。

preview.2 修复了以下问题：

- 缩小输出时先缩到目标尺寸再补帧，避免处理最终不会保留的高分辨率像素。
- 对时间戳确实符合恒定帧率的素材使用准确帧率，修正部分旧导出重新导入后无法得到精确 48 fps 的问题；任务进度会明确显示正在补帧。
- 缺少 Maxine 依赖时正确禁用受影响的功能，保留常规导出；缺少 FFmpeg 时，NVENC 探测不会导致服务启动失败。
- 取消排队任务时，如果恰逢 GPU 初始化失败，任务保持「已取消」。更新文件被占用时，关闭工作台并重跑即可继续安装。

## 当前功能

- 图片与视频增强，按实际 GPU 身份选择并校验组件；强度保持 0–200%，色彩融合 0–100%。
- 图片原画、结果和拖动对比；视频整段或选区处理、同步播放、实际源 PTS 暂停对齐、Alt 逐帧步进和浏览器显示差分。
- 适应、100%、滚轮缩放与平移，原始、720p、1080p、1440p、4K 输出保持素材比例。视频的 100% 指兼容预览像素，预览可能低于下载结果。
- 矩形原画保护、肤色/高光保护、增强差值时序稳定，以及 75%/50% 推理尺寸试调。默认完整精度，额外稳定与保护关闭。
- 按内容、有效参数和实际运行环境复用成片；复用无损增强段重新编码；在缓存预算内复用模型预测重新合成。
- 单主增强任务串行队列、批量添加、视频分段暂停/继续和服务重开接续。图片运行中可取消，暂不支持中途暂停。
- PQ/HLG 和高位深原始帧链路，支持 HDR BT.709、BT.2020、P3-D65；原片与结果使用一致的 SDR 浏览器显示代理。
- 按目标容器能力保留多音轨、字幕、章节、附件和适用静态 HDR 元数据；明确不沿用原画专属动态 HDR 映射。
- 任务日志、阶段耗时、实际组件身份、连续视频自检、组件本地校验导入/回退和应用增量更新/回退。
- 保存自定义设置，历史命名、满意标记和复用设置；缓存清理先预览并保护当前、满意、活动与暂停任务。
- 无边框 WebView2 窗口、深浅主题、普通窗口实时玻璃；最大化使用不透明主题底色，还原恢复玻璃偏好。适配小窗口与 200% 显示缩放。

![右方布局下的分割对比](docs/desktop.png)

[查看下方布局的并排对比](docs/desktop-light.png)

## 获取与运行

上方链接为当前预览更新包。正式版 v1.4.0 的完整附件为：

- [`DLSS-Studio-Windows-x64.zip`](https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/download/v1.4.0/DLSS-Studio-Windows-x64.zip)：包含 310.9.16.0 运行库的 v1.4.0 便携环境，不含预览版的超分或补帧入口。
- [`DLSS-Studio-Windows-x64.zip.sha256`](https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/download/v1.4.0/DLSS-Studio-Windows-x64.zip.sha256)：ZIP SHA-256，见附件校验文件。

本次没有模型增量包。旧版应用增量工具不替换模型 DLL，不能用旧应用增量包完成本次升级。GitHub 自动生成的 Source code 压缩包只有源码，不含可直接运行的完整环境。

将完整包解压到可写目录，双击 `DLSS Studio.exe`。Python 与依赖已内置；独立窗口需要 Microsoft WebView2，缺少时可选择通过微软引导组件联网安装。不要在 ZIP 内直接运行或单独移动 EXE。

窗口右上角“浏览器”打开当前实例的实际地址，通常为 `http://127.0.0.1:7860/`。7860 被占用时，EXE 在 7860–7959 选择可用端口。服务只监听 `127.0.0.1`。外部浏览器与独立窗口各自保存工作台，共用处理服务；请保持 EXE 开启或最小化，关闭时会停止它启动的服务。手动 `start-web.bat` 默认使用 7860，优先复用同一目录的服务，端口被其他程序或另一工作台占用时自动避让。关闭桌面窗口时，任务忙碌或状态未知都会要求确认。

需要 Windows 10/11 x64 和兼容的 NVIDIA 显卡、驱动；CPU 编码不能代替神经渲染所需显卡。本版在 RTX PRO 6000 Blackwell、驱动 591.86、原版 NR 310.9.16.0 上完成短样片真实渲染。此结果不构成该 DLL 精确最低驱动要求，也不代表 RTX 30/40 实机或全部硬件均已验证。

三套配置对应两份 NR DLL：

| 配置 | 当前运行库身份 |
| --- | --- |
| RTX 30 / 40 | 共用 ShortFuse / OpenNR 社区兼容版，310.9.16.0，276,162,560 bytes，未签名；SHA-256 `CDFA6C1EC784867182164C7836F324F087B5C9F374D0C9FE46F54999FEABF3ED` |
| RTX 50 | NVIDIA 原版，310.9.16.0，266,424,944 bytes，NVIDIA Authenticode 签名有效；SHA-256 `2BC19BC09A7B89DD44F73E2AC0108FCC586E2154BDD0830F242F4F040E28789F` |

RTX 50 文件从 [LoreanXavier 镜像](https://github.com/LoreanXavier/pt-dlss5-runtime/releases/tag/dlssnr-310.9.16) 取得，与 [NVIDIA RTX Remix 1.6.1 官方 CRC](https://github.com/NVIDIAGameWorks/rtx-remix/releases/download/remix-1.6.1/rtx-remix-for-x64-games-release-remix-1.6.1-crc.txt) 完全匹配；RTX 30/40 文件来自 [RankFTW 固定发布](https://github.com/RankFTW/rhi-repo/releases/tag/dlssnr-310.9.16)。下载资产、附件与 DLL 的固定哈希见 `packaging/dlss5-catalog.json`，运行身份见 `app/dlss5-components.json`。文件匹配或签名有效只确认身份，不扩大官方支持范围或保证实际渲染成功。

新默认使用较轻量的 NR 网络 **Preset B（I32 值 2）**；它与既有默认 / 自然 / 电影外观风格独立，运行库更新不新增界面选项。

## 参数、复用与接续

修改设置后，现有预览与下载仍属于已经生成的版本，界面显示“设置待应用”，重新处理才生成新版本。最近结果中的“打开素材”切换工作台，“后台继续”保留当前素材、预览和下载。完成提示中可检查实际编码、帧率及回退说明。“差分”显示浏览器中两路显示画面的差别，不是原始 HDR 像素误差测量。暂停时根据实际源 PTS 和输出映射对齐；帧映射不可用会退回媒体时间，播放同步不承诺每个刷新瞬间严格同帧。

矩形保护固定在画面坐标中，不自动跟踪人物；肤色保护是颜色判断，不是人脸识别。时序稳定只作用于增强改变量，遮挡、运动不可靠和切镜头时降低复用或重置，过强可能减慢变化响应。降低推理比例保留输出尺寸及原画底图，但可能减少模型细节，默认完整精度。

| 设置变化 | 可复用阶段 |
| --- | --- |
| 素材、范围、有效参数和环境相同 | 直接复用成片，不调用模型 |
| 视频仅改编码、码率、容器等导出选项 | 已增强无损段，重做编码和封装 |
| 图片改细节、色彩或保护 | 预算内模型阶段，重新合成 |
| 视频改细节、色彩、时序稳定或保护 | 预算内原始模型预测，重新合成与编码，仍可能解码和计算光流 |
| 从同一起点缩短片段预览或减少测试帧数 | 已保存的模型预测覆盖所需帧时，逐帧校验并复用，按当前自定义设置合成 |
| 改尺寸、模型风格/强度、运动、推理比例或实际运行环境 | 通常需要重算模型 |

单层视频在任务结束后释放 GPU。连续预览可复用已保存的预测，前提是模型参数、运行环境和预热起点相符。每个取用的帧都会校验输入及预测数据的 SHA-256。延长预览时会查找覆盖新范围的历史任务，找不到可用预测时正常推理。旧格式的模型预测在首次需要时重建。

原始模型预测缓存按单视频段预计不超过 1 GiB 启用；图片模型中间缓存总预算 1 GiB，视频模型预测总预算 2 GiB。超预算淘汰可重算中间项，成片及接续无损段不随这项自动淘汰删除。4K 长片不保证后处理始终免推理。时间轴区间与按钮提示仅说明复用机会，实际执行仍校验源及运行身份。

主增强任务串行执行，最多 64 个等待任务。批量添加按当时设置处理同类素材的完整范围，不接管当前工作台。视频暂停会等待当前段保存；继续仅补未完成段。关闭后已提交段保留，重开从最近结果继续；未提交当前段可能重算。等待项恢复排队，手动暂停项仍等待继续。图片中断、旧记录缺接续信息时重新处理。更换驱动、模型、工具或改动源后会拒绝混用旧段。

分段采用前置预热和同源 PTS 重叠过渡，减少边界硬切，但不保证与任意连续 NGX 隐藏历史完全相同。

## 编码与 HDR 边界

默认 MP4：Windows 10 选 H.264，Windows 11 选 AV1；程序启动时探测对应 NVENC，不可用则选 CPU。预览版中，实际导出遇到硬件编码器故障会自动重试并复用已增强片段：H.264 → CPU H.264，AV1 → CPU AV1，HEVC → MP4/MKV 内的 CPU AV1 或 MOV 内的 ProRes。任务详情会显示实际结果。推荐码率 1080p 及以下 6 Mbps、1440p 9 Mbps、4K 12 Mbps，保留恒定画质与自定义选项。

PQ/HLG 视频自动使用 16 bit RGBA 原始帧，在浮点线性域构造模型代理并回加增强差值，不依赖旧“HDR 线性色彩”复选框。支持 BT.709、BT.2020、P3-D65；未知 HDR 色域明确记录按 BT.2020，其他未验证已知色域会提示。SDR 代理沿用现有 sRGB 近似，不宣称逐片母版校准。

HDR 选支持的 10 bit 编码或高精度母版格式；H.264 导出明确映射为 SDR。浏览器原片和结果预览使用一致的 SDR BT.709 映射，通常限制在 1920×1080 范围，不是原生 HDR 显示。源预览后台生成，准备时仍可提交增强，失败可重试，原片不被替换。

保留适用的静态 Mastering Display 和 MaxCLL/MaxFALL 元数据，**不沿用或重建 Dolby Vision、HDR10+、HDR Vivid 动态映射**。多音轨、字幕、章节、附件按容器兼容性处理，不兼容流在日志说明；请检查重要素材导出后的媒体信息。

## 维护和数据

数据位于 `app/uploads/`、`app/ui_out/` 与 `app/studio-state.json`，窗口数据位于 `desktop-profile/`，便携服务日志在 `logs/desktop-server.log`。迁移时先关闭旧包，再一起复制上述素材、输出和任务索引；旧 v1.0.0 没有任务索引，文件可留存但不会自动变成历史记录。不要用旧程序文件覆盖新程序。

底部状态按钮可查看日志、复制诊断及运行真实连续视频自检。组件“已匹配”与“实际成功渲染”分别记录；自检跳过缓存。模型耗时 0 和命中帧数可核对是否真正免推理，整次任务仍可能需要其他阶段。

本次升级使用新完整包：先关闭旧程序，将新包解压到独立目录，保留旧包。制作工作区保留旧 310.8 文件及组件回退记录；新包只带当前两份 NR DLL，根目录旧备用库和历史备份不进入发行包。要恢复旧运行库，可使用保留的旧包。

应用增量机制仍只更新应用、界面、启动器和渲染程序，不覆盖媒体、设置、模型、Python 或 FFmpeg，因此本次不提供模型增量包。`tools/components.py` 仍可列出、本地校验导入与回退已有组件，不联网下载。操作与数据位置见 [包内说明源码](packaging/README-package.txt)；人工使用遇到失败时可提供日志与复制诊断的信息。

## v1.4.0 发布审查修复

- 移除发行包中的旧 310.8 根目录备用 DLL；启动器改按组件清单与转发 DLL 检查环境。
- 打包使用单次已核对的组件清单快照，复制并校验快照中的对应文件，避免并发变更混入不同版本。
- 视频直接命中完整成片缓存时，继承实际片段起点和帧映射，保留原片与结果的 PTS 对齐信息。
- 原生 NGX 参数调用改用 SDK 正式类型，替换猜测的虚函数表调用。接口核对依据包括同编译器汇编与 SDK 静态库反汇编；这些静态证据及编译成功不等于 GPU 运行验证。

## v1.4.0 视频优化（2026-11-05）

已接入静止画面伪运动过滤、按帧率防重复触发的统一切镜检测，以及高精度视频的 GPU FP32 代理生成、增强差值、时序稳定、保护合成和 RGBA8/16 打包。时序稳定增加亮度增益补偿及有界三次采样；工作台不新增操作选项。缓存身份已升级，旧成片文件继续保留，新任务不混用旧模型中间结果和接续段。

本版完整包已包含这些改动，合并记录见 [PR #1](https://github.com/LeoSasion/DLSS5-Studio-Windows/pull/1)。R2 审查修订已在 RTX PRO 6000 Blackwell、驱动 591.86、原版 NR 310.9.16.0 上完成真实图片/视频 GPU 渲染及独立桌面 E2E。验证范围限于下述短样片与功能，不承诺跨显卡兼容性、普遍提速比例或与旧 CPU 路径逐字节相同。

当时的 RTX VSR 条件构建路径（`--rtx-video-sdk`）未启用。当前预览的独立 Maxine VSR/VFG 路径见上方使用说明。310.9.16 Network B 更轻量且输出更温和，不将其描述为与 A 画面相同的无损提速。

第二轮 R2 加入原尺寸 `detail=0` 原始帧直通、后处理批量提交、FP32 纹理轮换、FP16 缓存直接传输与六个相关着色器预编译。未启用模型缓存时跳过整帧缓存指纹；NR 日志明确区分推理、缓存和直通。新增 GPU 后处理耗时统计。原有强度和尺寸含义不变，仍不新增界面选项。

R2 基础预编译版本与源码着色器回退版本均已完成编译。审查修订另外修复起始弱切镜漏判、FPS/实际运动后端缓存身份和 NVOFA 失败清理，并修复设置弹窗滑块调节后丢失焦点。工作台不新增控件或操作层级。

本次验证通过：真实图片增强、48 帧视频增强、完整/75% 推理尺寸、模型重合成/成片缓存、零细节原始帧直通、PQ/HLG 16-bit、NVOFA/LK，以及桌面上传/下载、单帧捕获、对比播放、小窗口、主题和历史恢复。Python 90 项、前端状态 9 项及切镜 C++ 回归通过。视频导出独立核对为 320×180、24 fps、48 帧、2 秒，含 AAC 音轨；本机 NVENC 不可用时自动选用 CPU AV1。4K 横竖测试仅覆盖预览布局，未进行长 4K NR 导出或 RTX 30/40 实机验证。

模型缓存实测可复用全部 48 帧预测而不再执行 NR；同设置成片缓存下载逐字节一致。RGBA8/16 零细节直通逐字节保留解码帧；PQ/HLG 全画面保护相对原始 16-bit 帧最大误差为 1/0 个量化级。这些结果验证功能和精度，不等同于主观画质评测。`build_package.py --engine-out <编译目录>` 可单独制作预览。

实施范围、SDK 启用条件和原项目 MIT 归属见 [VIDEO-QUALITY.md](source/VIDEO-QUALITY.md)。

## 源码与构建

当前 C++ 引擎源码已收录在 `source/`，不需要以其他项目的旧 EXE 替代本版实现。源码仓库不包含模型、FFmpeg、完整 Python 环境与发布 ZIP。

1. 安装 Python 3.10 x64，在根目录创建环境并安装锁定依赖。
2. 取得适用条款允许的 FFmpeg/FFprobe、SR 和 NR 运行 DLL，放在 `app/out/`。`packaging/fetch_dlss5.py` 按 `packaging/dlss5-catalog.json` 的固定资产 API 和哈希，通过 HTTPS 下载并核对附件、DLL；全部配置就绪后原子切换，保留旧文件与回退历史。当前三套配置使用两份不同 NR DLL。它不提供 SR DLL 或 FFmpeg。
3. 如需从源码构建引擎，运行 `bootstrap_compiler.py` 下载并校验官方 MSVC/Windows SDK 和 NGX 链接库，解压到工作区缓存，不安装系统编译器。Microsoft/NVIDIA 组件保留原许可。
4. 构建输出在 `source/out/`，复制引擎 EXE 和转发 DLL 到 `app/out/` 后可启动服务。编译成功本身不表示运行验证通过；本分支已完成上述指定硬件与短样片验证，其他环境仍需验证。

```powershell
python -m venv app/.venv
.\app\.venv\Scripts\python.exe -m pip install -r app/requirements-installed.txt
.\app\.venv\Scripts\python.exe -X utf8 -B packaging/bootstrap_compiler.py
.\app\.venv\Scripts\python.exe -X utf8 -B packaging/build_engine.py
Copy-Item source/out/video2dlssnr.exe app/out/video2dlssnr.exe
Copy-Item source/out/nvngx.dll_dlssnr.dll app/out/nvngx.dll_dlssnr.dll
Copy-Item source/out/engine-build.json app/out/engine-build.json
.\start-web.bat
```

准备好依赖与 `app/out/` 后，可构建到新暂存目录并归档：

```powershell
.\app\.venv\Scripts\python.exe -X utf8 -B packaging/build_package.py --package packaging/build/DLSS-Studio-v1.4.0
.\app\.venv\Scripts\python.exe -X utf8 -B packaging/archive_package.py --package packaging/build/DLSS-Studio-v1.4.0 --output outputs/releases/v1.4.0/DLSS-Studio-Windows-x64.zip
```

如果 Python 环境和下载缓存位于另一目录，按[构建说明](packaging/BUILD.md)用 `--workspace` 指定依赖位置。从当前检出编译引擎，用 `--engine-out` 指定带 `engine-build.json` 的输出目录。打包时核对源码摘要、引擎、转发 DLL 和缓存协议。见[源码归属与治理记录](docs/architecture-governance.md)。

[本地迭代说明](docs/workbench-iteration.md)包含索引恢复、键盘操作、升级恢复及无头测试方法。

构建脚本拒绝覆盖非空暂存目录；已有目录请换新路径。打包会获取固定 WebView2 SDK 并验证微软引导安装器签名。上述命令是构建说明，不代表本次运行库已通过运行测试。历史测试媒体与大型验证输出不进入发行 ZIP。

## 历史验证与限制

2026-11-05 的 v1.4.0 在原版 NR 310.9.16.0 上完成了上述真实 GPU 与桌面 E2E 验证；Python 90 项、前端状态 9 项及切镜 C++ 回归通过。完整包从已验证代码和同一处理引擎生成，逐文件校验后发布。尚未完成 RTX 30/40 实机、长视频或长 4K NR 性能对比，不能从短样片结果推导普遍提速或主观画质保证。

以下为 **2026-10-26 旧 310.8 运行库**的历史验证，不能作为 310.9.16.0 通过的依据：源码回归 90 项 Python、9 项 Node 通过；原生套件 31 项、0 跳过、4695 断言通过，独立后处理数学测试 26658 断言通过。另行完成 SDR8/16、PQ/HLG、P3-D65、缓存免推理重合成、PTS/媒体封装、真实 192 帧暂停重开接续和两轮完整桌面测试。当日完整 ZIP 经中文空格路径独立解压，9087 个载荷文件校验、包内 Python、端口避让、真实图片/视频处理及完整原生桌面工作流通过；历史报告位于 `outputs/optimization-package-verification-20261026.json`。

当时指定原始 16 bit 样片 detail=0 逐样本一致，有损编码不作同样承诺。192 帧样片暂停接续与同分段配置不中断运行的 33,177,600 字节一致，不意味着任意分段与连续模型隐藏历史一致，也不表示新版已完成相同检查。

旧运行库的 640×360、60 帧引擎对照中，传输缓冲复用与安全提交合并带来排除初始化的稳定吞吐提升：运动补偿开启约 22.6%，关闭约 27.3%，前后输出字节一致。仅指当时指定机器的小尺寸原始引擎，不外推新版运行库、完整导出、4K 或其他显卡。更多硬件、长电影、主观人像质量和动态 HDR 重建不在历史已验证承诺内。

原始帧协议与缓存限制见 [ENGINE-PROTOCOL.md](source/ENGINE-PROTOCOL.md)。本地证据位于 `outputs/core-optimization-validation/`、`outputs/optimization-video-2026-10-26/` 和独立包验证报告；这些测试媒体、输出与大型证据不随源码或发行包附带。

## 目录与许可

| 路径 | 用途 |
| --- | --- |
| `app/web/` | 中文工作台、播放器、参数和历史 |
| `app/studio_server.py`、`studio_storage.py` | API、串行队列、状态与历史 |
| `app/studio_cache.py`、`process_runner.py` | 内容缓存、接续与自有进程管理 |
| `app/nr_video.py`、`video_pipeline.py`、`render_engine.py` | 视频时间戳、媒体、高精度处理和编码 |
| `app/gpu_runtime.py`、`component_store.py` | 实际 GPU/模型身份与本地组件管理 |
| `source/` | C++ 引擎、转发器、原生测试和协议 |
| `packaging/` | 便携编译、桌面壳、构建、更新及说明 |
| `tests/` | Python、Node 和工作台回归 |

引擎来源为 [DaniilSokolyuk/video2dlssnr](https://github.com/DaniilSokolyuk/video2dlssnr)，来源及本地修改已明确归属。当前三套配置、两份 310.9.16.0 NR DLL 的来源、字节数和 SHA-256 见 `app/dlss5-components.json` 与 `packaging/dlss5-catalog.json`，适用条款独立于本项目。自动组件匹配不会扩大 NVIDIA 官方支持范围。

第三方组件、Python 依赖、FFmpeg、NVIDIA DLL、WebView2 和图标保留各自条款，不统一套用 MIT。[LICENSE](LICENSE)、[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) 和各组件附带许可提供具体范围。

本项目原创部分采用 MIT 许可；[引擎 MIT 许可](source/THIRD-PARTY-engine-LICENSE.txt)及第三方原有归属继续保留。本项目并非 NVIDIA 官方产品。
