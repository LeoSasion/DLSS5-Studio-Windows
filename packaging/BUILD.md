# 在准备好的 Windows 环境中构建

从源码检出目录运行命令。将示例中的工作区设为已备好依赖的目录，包含 `app/.venv`、`app/out`、`packaging/cache/portable-msvc` 与 `source/third_party/nvngx/lib/nvsdk_ngx_s.lib`。如果依赖与源码在同一目录，可省略两处 `--workspace`。

以下命令先编译并运行无需 GPU 的原生测试，再在新目录暂存便携版。`--build-dir` 放置中间文件，`--out` 放置程序、转发 DLL、测试程序和 `engine-build.json`。测试程序不会打入便携版。

```powershell
$workspace = "D:\DLSS5"
$python = Join-Path $workspace "app\.venv\Scripts\python.exe"
& $python -X utf8 -B packaging/build_engine.py --workspace $workspace --build-dir source/build/portable --out source/out --tests --no-gpu
if ($LASTEXITCODE -ne 0) { throw "引擎构建失败" }
& $python -X utf8 -B packaging/build_package.py --workspace $workspace --engine-out source/out --package packaging/build/stage --readme packaging/README-nvidia-preview.txt
```

构建脚本对本次编译的 C++ 源码、头文件、着色器及编译脚本计算摘要，记录输出文件的 SHA-256，并查询引擎协议与视频缓存版本。打包时会重新检查这些值。省略 `--engine-out` 时，优先选择本检出 `source/out` 中带构建记录的引擎，缺少记录才尝试工作区 `app/out`。校验失败后请重新编译。该记录用来发现构建混用，不能认证发布方身份。

CPU 测试不能验证 GPU 实际缓存命中。交付前在目标硬件上用同一素材和参数先处理较长片段，再处理相同起点的较短片段。选择能放进缓存的小样片，核对第二次处理的模型评估帧数为 0，缓存命中数等于请求帧数，同时检查输出视频帧和音频时间戳。

Windows 发布引擎和转发库使用 /MT 与同版本的 nvsdk_ngx_s.lib。构建时检查两个文件的导入表，发现依赖外部 VC++ 运行库时终止。完整包附带 Microsoft 签名的 Evergreen x64 离线安装程序，仅在缺少 WebView2 且用户确认时执行。旧预览版原地更新继续使用原有的 WebView2 环境。

## Windows 首次安装与增量升级

在 `app/web/version.json` 中设置版本。构建时会将不随小包分发的运行文件摘要写入暂存目录的版本信息。始终使用新的完整暂存目录生成附件，避免把个人文件加入包内。安装器使用 Windows 的 .NET Framework 4.x 编译器，安装时不请求提权。

```powershell
$stage = "packaging/build/stage"
$tag = (Get-Content -LiteralPath "$stage/app/web/version.json" -Raw | ConvertFrom-Json).version
$prefix = "outputs/DLSS-Studio-$tag"
& $python -B packaging/archive_package.py --package $stage --folder "DLSS-Studio-$tag" --output "$prefix-Windows-x64-Portable.zip"
& $python -B packaging/build_setup.py --archive "$prefix-Windows-x64-Portable.zip" --output "$prefix-Windows-x64-Setup.exe"
& $python -B packaging/build_update.py --package $stage --output "$prefix-Update.zip"
```

将三个产物和同名 `.sha256` 文件一并发布。桌面程序按版本和文件名匹配 GitHub Release，检查 API 中的 SHA-256 后只读取内层 `patch.zip`。升级前逐个核对运行环境和待替换文件，提交后检查文件及 Python 导入。保留 `updates/history` 供回退。更新中断时可退出工作台并重新执行同一安装包，或在原目录运行 `runtime\python.exe tools\incremental_update.py recover .` 恢复事务。

安装器的 `--install-test <新目录>` 与更新程序的 `--update-test <旧版目录副本>` 仅执行安装流程，不显示窗口、不创建快捷方式、不启动应用。请用私有副本测试。运行 `python -B tests/headless_workbench.py --package <安装目录> --out <报告目录> --first-run` 验证示例和设备推荐，省略 `--first-run` 验证常规工作台。两者需要可用的 RTX 显卡与带 Chromium 的 Playwright。
