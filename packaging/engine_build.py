"""Bind the engine and forwarder to the source inputs used by build_engine.py."""
import hashlib
import json
from pathlib import Path
import subprocess


MANIFEST = "engine-build.json"
REQUIRED = ("video2dlssnr.exe", "nvngx.dll_dlssnr.dll")
PROTOCOL = {"renderer": "dlss-studio-native", "protocol": 2, "video_nr_cache_version": 3}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_digest(root):
    inputs = [root / "packaging" / name for name in ("build_engine.py", "compile_engine_shaders.py")]
    for folder in ("src", "forwarder", "third_party"):
        inputs += [p for p in (root / "source" / folder).rglob("*")
                   if p.suffix.lower() in {".cpp", ".h", ".hpp", ".inc", ".hlsl"} and p.is_file()]
    files = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
             for p in inputs}
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def payload(folder):
    names = (*REQUIRED, "nvngx_vsr.dll") if (folder / "nvngx_vsr.dll").is_file() else REQUIRED
    return {name: sha(folder / name) for name in names}


def check_protocol(folder):
    output = subprocess.check_output([str(folder / REQUIRED[0]), "--nr-capabilities"], timeout=15,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    value = json.loads(output)
    if not isinstance(value, dict) or any(value.get(k) != v for k, v in PROTOCOL.items()):
        raise ValueError("引擎协议或视频缓存版本不兼容。")


def record_build(root, out, source_sha, ngx_sha):
    if source_digest(root) != source_sha:
        raise ValueError("构建过程中源码发生变化，请重新编译。")
    check_protocol(out)
    data = {"version": 1, "source_sha256": source_sha, "ngx_import_sha256": ngx_sha,
            "capabilities": PROTOCOL, "files": payload(out)}
    temp = out / (MANIFEST + ".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temp.replace(out / MANIFEST)


def verify_build(root, folder):
    try:
        data = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1 or data.get("source_sha256") != source_digest(root):
            raise ValueError("引擎源码版本不一致。")
        if data.get("files") != payload(folder) or data.get("capabilities") != PROTOCOL:
            raise ValueError("引擎或转发 DLL 校验失败。")
        check_protocol(folder)
        return data
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError(f"引擎验证失败 ({folder})，请由当前源码运行 packaging/build_engine.py "
                         f"并将输出目录传给 --engine-out。{exc}") from exc
