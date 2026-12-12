DLSS Studio · Windows x64 · v1.5.0-preview.6 本地构建

使用可写的独立文件夹，保留整个目录。双击 DLSS Studio.exe 打开工作台。窗口右上角可以在浏览器打开同一工作台。桌面窗口需要 Microsoft WebView2。本目录使用独立的历史和缓存，原来的安装与在途任务应保留在原目录。

播放时可以直接打开“对比”。Alt 加左右方向键可逐帧查看，放大后用方向键平移画面。原有画质和分段参数不变。引擎及处理脚本已更新，旧版本未完成的任务请在旧环境中保留。

选择图片或视频，上传后调整增强设置并开始处理。导出时会检查文件格式和音轨，结果处显示实际编码、帧率和回退说明。原画保护支持拖动框选，也可以用方向键移动，Shift 加方向键调整大小，Enter 确认，Escape 取消。

“最近结果”里的“打开素材”切换前台。“后台继续”只把该任务加回队尾。不同窗口可以分别命名和标记满意。断开连接后，请保留原工作台，重连时会用原请求编号核对提交结果。

清理前请核对预览。满意、活动和暂停任务会受到保护。找不到归属的目录会跳过。出现只读提示时，先完整备份 app 下的 studio-state.json、studio-state.json.bak、uploads 和 ui_out，保留损坏索引，以便检查和恢复。

本地构建包含工作台、内置 Python、FFmpeg、原生引擎及按显卡选用的 NR 组件。需要兼容的 NVIDIA 显卡与驱动。可选 Maxine 与 FRUC 运行库未随此包分发，相关功能依本机可用组件而定。第三方说明见 licenses 和 THIRD-PARTY-NOTICES.md。根目录 manifest.json 供文件完整性核对使用。

本目录为本地完整构建。公开更新包及校验文件见 https://github.com/LeoSasion/DLSS5-Studio-Windows/releases/tag/v1.5.0-preview.6
