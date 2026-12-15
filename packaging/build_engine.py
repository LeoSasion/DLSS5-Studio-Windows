"""Build the actual NR engine, including from an extracted portable MSVC toolchain."""
import argparse
import os
from pathlib import Path
import subprocess
import shutil
from compile_engine_shaders import compile_shaders
from engine_build import record_build, sha, source_digest


ROOT = Path(__file__).resolve().parents[1]


def portable_environment(workspace=ROOT):
    base = workspace / "packaging/cache/portable-msvc"
    candidates = sorted((base / "msvc/VC/Tools/MSVC").glob("*"), reverse=True)
    sdk_versions = sorted((base / "sdk/c/Include").glob("*"), reverse=True)
    if not candidates or not sdk_versions:
        raise RuntimeError("缺少便携 MSVC/Windows SDK。先运行 packaging/bootstrap_compiler.py。")
    vc, sdk = candidates[0], base / "sdk/c"
    version = sdk_versions[0].name
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join([str(vc / "bin/Hostx64/x64"),
                                    str(sdk / "bin" / version / "x64"), env.get("PATH", "")])
    env["INCLUDE"] = os.pathsep.join(str(p) for p in [vc / "include"] +
                                     [sdk / "Include" / version / name for name in ("ucrt", "shared", "um", "winrt")])
    env["LIB"] = os.pathsep.join(str(p) for p in (
        vc / "lib/x64", vc / "lib/onecore/x64", sdk / "ucrt/x64", sdk / "um/x64"))
    return str(vc / "bin/Hostx64/x64/cl.exe"), env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests", action="store_true")
    parser.add_argument("--no-gpu", action="store_true", help="With --tests, skip native tests requiring a GPU")
    parser.add_argument("--workspace", type=Path, default=ROOT,
                        help="Prepared directory containing packaging/cache/portable-msvc and the NGX import library")
    parser.add_argument("--build-dir", type=Path, default=ROOT / "source/build/portable")
    parser.add_argument("--out", type=Path, default=ROOT / "source/out")
    parser.add_argument("--runtime-shaders", action="store_true",
                        help="Compile the source-build fallback instead of embedded shader bytecode")
    parser.add_argument("--rtx-video-sdk", type=Path,
                        help="Locally obtained NVIDIA RTX Video SDK root (optional)")
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    compiler, env = portable_environment(workspace)
    source = ROOT / "source"
    source_sha = source_digest(ROOT)
    out = args.out.resolve()
    if not args.rtx_video_sdk and (out / "nvngx_vsr.dll").exists():
        raise RuntimeError("无 VSR 的构建目标目录中存在旧 VSR DLL；请改用空输出目录。")
    out.mkdir(parents=True, exist_ok=True)
    build = args.build_dir.resolve()
    build.mkdir(parents=True, exist_ok=True)
    includes = [source / p for p in ("third_party/nvngx/include", "third_party/stb",
                                     "third_party/nvof", "src", "forwarder")]
    flags = ["/nologo", "/std:c++17", "/EHsc", "/W3", "/O2", "/MT", "/DNDEBUG",
             "/utf-8", "/D_CRT_SECURE_NO_WARNINGS"]
    if args.rtx_video_sdk:
        sdk = args.rtx_video_sdk.resolve()
        helper = sdk / "include/nvsdk_ngx_helpers_vsr.h"
        runtime = sdk / "bin/Windows/x64/rel/nvngx_vsr.dll"
        if not helper.is_file() or not runtime.is_file():
            raise RuntimeError("RTX Video SDK 缺少 VSR 官方头文件或运行库。")
        # Check the original signature before allowing the runtime into a build.
        command = "$s=Get-AuthenticodeSignature -LiteralPath $env:STUDIO_VSR_RUNTIME; if($s.Status -ne 'Valid' -or $s.SignerCertificate.Subject -notmatch 'NVIDIA'){exit 1}"
        sdk_env = os.environ.copy(); sdk_env["STUDIO_VSR_RUNTIME"] = str(runtime)
        subprocess.run(["powershell.exe", "-NoProfile", "-Command", command], check=True, env=sdk_env)
        (build / "studio_vsr_sdk.h").write_text(
            '#pragma once\n#include <nvsdk_ngx_helpers.h>\n#include "' + helper.as_posix() + '"\n', encoding="utf-8")
        includes.insert(0, sdk / "include")
        flags += ["/DSTUDIO_RTX_VIDEO_SDK"]
    compile_shaders(build / "studio_shader_bytecode.h")
    includes += [build]
    if not args.runtime_shaders:
        flags += ["/DSTUDIO_PRECOMPILED_SHADERS"]
    include_flags = ["/I" + str(path) for path in includes]
    shared = [source / "src" / (name + ".cpp") for name in (
        "common", "image", "gpu", "dlss", "cli", "pipeline", "nr", "optflow", "optflow_nvof", "nr_gpu_post", "vsr", "slprobe")]
    ngx = workspace / "source/third_party/nvngx/lib/nvsdk_ngx_s.lib"
    if not ngx.is_file():
        raise RuntimeError("缺少 NVIDIA NGX import library。先运行 packaging/bootstrap_compiler.py。")
    ngx_sha = sha(ngx)
    libraries = [str(ngx), "d3d12.lib", "dxgi.lib", "d3dcompiler.lib", "dxguid.lib",
                 "advapi32.lib", "user32.lib", "version.lib", "shell32.lib"]

    def compile_target(name, sources, extra=None, link=None):
        obj = build / name
        obj.mkdir(exist_ok=True)
        command = [compiler] + flags + include_flags + (extra or []) + [
            "/Fo" + str(obj) + os.sep, "/Fe" + str(out / name)] + [str(p) for p in sources] + ["/link"] + (link or [])
        print("Building " + name, flush=True)
        subprocess.run(command, cwd=source, env=env, check=True)

    compile_target("video2dlssnr.exe", shared + [source / "src/main.cpp"], link=libraries)
    compile_target("nvngx.dll_dlssnr.dll", [source / "forwarder/nvngx_fwd.cpp"],
                   extra=["/LD"], link=["kernel32.lib"])
    if args.rtx_video_sdk:
        shutil.copy2(runtime, out / "nvngx_vsr.dll")
    # A dev machine often has the VC redistributable, a fresh Windows install may not.
    for name in ("video2dlssnr.exe", "nvngx.dll_dlssnr.dll"):
        imports = subprocess.check_output([str(Path(compiler).with_name("dumpbin.exe")), "/dependents",
                                           str(out / name)], env=env).lower()
        if any(prefix in imports for prefix in (b"vcruntime", b"msvcp14", b"concrt14")):
            raise RuntimeError(name + " 仍依赖外部 Visual C++ 运行库。")
    if args.tests:
        scene_test = source / "tests/scene_history_tests.cpp"
        if scene_test.is_file():
            compile_target("scene_history_tests.exe", [scene_test], link=[])
            subprocess.run([str(out / "scene_history_tests.exe")], cwd=source, check=True, env=env)
        post_test = source / "tests/nr_post_tests.cpp"
        if post_test.is_file():
            compile_target("nr_post_tests.exe", [post_test], link=[])
            subprocess.run([str(out / "nr_post_tests.exe")], cwd=source, check=True, env=env)
        compile_target("video2dlssnr_tests.exe", shared + [source / "tests/test_main.cpp"], link=libraries)
        options = ["--no-gpu"] if args.no_gpu else []
        subprocess.run([str(out / "video2dlssnr_tests.exe"), *options], cwd=source, check=True, env=env)
    if sha(ngx) != ngx_sha:
        raise RuntimeError("NGX import library changed during compilation")
    record_build(ROOT, out, source_sha, ngx_sha)
    print("Built engine and forwarder in " + str(out), flush=True)


if __name__ == "__main__":
    main()
