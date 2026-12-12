# 在准备好的 Windows 环境中构建

从源码检出目录运行命令。将示例中的工作区设为已备好依赖的目录，包含 `app/.venv`、`app/out`、`packaging/cache/portable-msvc` 与 `source/third_party/nvngx/lib/nvsdk_ngx_d.lib`。如果依赖与源码在同一目录，可省略两处 `--workspace`。

以下命令先编译并运行无需 GPU 的原生测试，再在新目录暂存便携版。`--build-dir` 放置中间文件，`--out` 放置程序、转发 DLL、测试程序和 `engine-build.json`。测试程序不会打入便携版。

```powershell
$workspace = "D:\DLSS5"
$python = Join-Path $workspace "app\.venv\Scripts\python.exe"
& $python -X utf8 -B packaging/build_engine.py --workspace $workspace --build-dir source/build/portable --out source/out --tests --no-gpu
if ($LASTEXITCODE -ne 0) { throw "引擎构建失败" }
& $python -X utf8 -B packaging/build_package.py --workspace $workspace --engine-out source/out --package packaging/build/stage
```

构建脚本对本次编译的 C++ 源码、头文件、着色器及编译脚本计算摘要，记录输出文件的 SHA-256，并查询引擎协议与视频缓存版本。打包时会重新检查这些值。省略 `--engine-out` 时，优先选择本检出 `source/out` 中带构建记录的引擎，缺少记录才尝试工作区 `app/out`。校验失败后请重新编译。该记录用来发现构建混用，不能认证发布方身份。

CPU 测试不能验证 GPU 实际缓存命中。交付前在目标硬件上用同一素材和参数先处理较长片段，再处理相同起点的较短片段。选择能放进缓存的小样片，核对第二次处理的模型评估帧数为 0，缓存命中数等于请求帧数，同时检查输出视频帧和音频时间戳。
