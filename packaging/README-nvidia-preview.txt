DLSS Studio v1.5.0-preview.6 — 双视频对比播放与工作台优化（Windows x64）

先把正式版 v1.4.0 Windows x64 完整包解压到新目录，再将本更新包解压到同一目录。关闭工作台后，在该目录运行 .\runtime\python.exe .\apply-preview.py，安装成功后双击 DLSS Studio.exe。NR 运行库保持 310.9.16.0。NVENC 初始化失败可复用已完成的增强结果改用 CPU 编码。

在旧安装中完成未结束的任务并保留原目录和成片。新版校验引擎和运行环境，旧断点及预测缓存可能需要重新计算。更新中断后，请关闭工作台，使用同一份更新包重新执行安装命令。

播放原片时可直接切换到“对比”。拖动分隔线查看两侧画面，暂停后用 Alt + 左右方向键逐帧查看。仅用方向键可平移放大后的画面。部分不易直接播放的素材会先生成显示预览。显示预览不改变下载文件。

“最近结果”中的“打开素材”切换前台，“后台继续”保留正在查看的素材。清理前核对预览，活动、暂停和已标记满意的结果受到保护。若历史索引只读，先完整备份旧目录再恢复。

Maxine VSR/VFG 和 FRUC 不随本 ZIP 分发。启用 Maxine 时，请先退出程序，按 GitHub README 的指引将官方 NVIDIA VFX wheel 和两个依赖解压到本目录的 app/out/nvidia-vfx，然后重开程序。

超分：上传 SDR 视频，在原来的输出尺寸中选择比源片更大的尺寸，例如 720p 到 1080p。已配置 Maxine 且输入匹配时会自动尝试 VSR High，没有独立开关；可查看任务日志确认。

补帧：在视频设置的“媒体与时间”下勾选“补帧 ×2”，再点“开始处理”。支持的 SDR 恒定帧率素材可从 24 fps 变为 48 fps、30 fps 变为 60 fps，音轨和片长保持原时间线。该选项默认关闭。没有补帧组件、素材格式不适用时会保留原帧率。

RTX 40/50 的补帧方案是 Maxine VFG；在 RTX PRO 6000 Blackwell 上验证了短样片，RTX 40 尚未实机验证；未进行长片压力测试。RTX 30 的 FRUC 仍是开发预览，需 NVIDIA Optical Flow SDK 5.0.7，尚未实机验证；不要将它视为已交付的补帧功能。

发布页：https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/tag/v1.5.0-preview.6
准备方法：https://github.com/LeoSasion/DLSS5-Studio-Windows#使用-nvidia-超分和补帧
