DLSS Studio v1.5.0-preview.5 — 单层视频预览与重新导出（Windows x64）

先把正式版 v1.4.0 Windows x64 完整包解压到新目录，再将本更新包解压到同一目录。关闭工作台后，在该目录运行 .\runtime\python.exe .\apply-preview.py，安装成功后双击 DLSS Studio.exe。NR 运行库保持 310.9.16.0。NVENC 初始化失败可复用已完成的增强结果改用 CPU 编码。

保留旧安装目录和成片。preview.5 更新了原生引擎和预测缓存格式，preview.4 及更早版本的断点不保证跨版本接续。建议在旧安装中完成在途任务。最终编码仍可用「暂停 / 继续」。

从相同起点缩短视频预览，或只调细节、色彩和时序稳定度重新导出时，程序会自动复用覆盖所需帧的模型预测，并逐帧校验。首次导出仍需加载模型，本轮首次初始化没有提速。发布页提供五段短片的耗时、显存和逐帧对照。

Maxine VSR/VFG 和 FRUC 不随本 ZIP 分发。启用 Maxine 时，请先退出程序，按 GitHub README 的指引将官方 NVIDIA VFX wheel 和两个依赖解压到本目录的 app/out/nvidia-vfx，然后重开程序。

超分：上传 SDR 视频，在原来的输出尺寸中选择比源片更大的尺寸，例如 720p 到 1080p。已配置 Maxine 且输入匹配时会自动尝试 VSR High，没有独立开关；可查看任务日志确认。

补帧：在视频设置的“媒体与时间”下勾选“补帧 ×2”，再点“开始处理”。支持的 SDR 恒定帧率素材可从 24 fps 变为 48 fps、30 fps 变为 60 fps，音轨和片长保持原时间线。该选项默认关闭。没有补帧组件、素材格式不适用时会保留原帧率。

RTX 40/50 的补帧方案是 Maxine VFG；在 RTX PRO 6000 Blackwell 上验证了短样片，RTX 40 尚未实机验证；未进行长片压力测试。RTX 30 的 FRUC 仍是开发预览，需 NVIDIA Optical Flow SDK 5.0.7，尚未实机验证；不要将它视为已交付的补帧功能。

发布页：https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/tag/v1.5.0-preview.5
准备方法：https://github.com/LeoSasion/DLSS5-Studio-Windows#使用-nvidia-超分和补帧
