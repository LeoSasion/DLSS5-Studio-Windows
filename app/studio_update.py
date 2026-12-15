"""Desktop-only updater. No HTTP endpoint can write application files."""
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile

REPO = "LeoSasion/DLSS5-Studio-Windows"
VERSION = "app/web/version.json"
LIMIT = 100 * 1024 * 1024
REQUIRED = ("runtime/python.exe", "runtime/pythonw.exe", "runtime/python310.dll",
            "tools/incremental_update.py", "app/out/ffmpeg.exe", "app/out/ffprobe.exe",
            "app/dlss5-components.json", "app/out/nvngx_dlss.dll",
            "Microsoft.Web.WebView2.Core.dll", "Microsoft.Web.WebView2.WinForms.dll",
            "WebView2Loader.dll", "app/requirements-installed.txt")


def rank(tag):
    match = re.fullmatch(r"v(\d{1,5})\.(\d{1,5})\.(\d{1,5})(?:-preview\.(\d{1,5}))?", tag)
    if not match:
        raise ValueError("版本标识无效。")
    return tuple(int(n) if n is not None else 100000 for n in match.groups())


def get(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": "DLSS-Studio-Windows"})
    try:
        with urllib.request.urlopen(request, timeout=30) as stream:
            if not stream.url.startswith("https://"):
                raise ValueError("更新连接不安全。")
            data = stream.read(limit + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            raise ValueError("GitHub 暂时限制了请求，请稍后再检查更新。") from exc
        raise ValueError(f"GitHub 暂时无法提供更新（HTTP {exc.code}），请稍后重试。") from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise ValueError("无法连接 GitHub。请检查网络后重试，或从发布页获取离线更新包。") from exc
    if len(data) > limit:
        raise ValueError("更新文件超过大小限制，请下载完整包。")
    return data


def discover(current):
    records = json.loads(get("https://api.github.com/repos/" + REPO + "/releases?per_page=30", 2 << 20))
    best = current
    result = {"version": current, "available": False}
    for item in records:
        tag = item["tag_name"]
        if item.get("draft") or ("-preview." not in current and item.get("prerelease")):
            continue
        try:
            if rank(tag) <= rank(best):
                continue
        except ValueError:
            continue
        best = tag
        result = {"version": tag, "available": True, "manual": True}
        name = "DLSS-Studio-" + tag + "-Update.zip"
        url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
        for asset in item.get("assets", []):
            if (asset.get("name") == name and asset.get("browser_download_url") == url
                    and re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or "")
                    and 0 < asset["size"] <= LIMIT):
                result.update(manual=False, url=url, sha=asset["digest"][7:], size=asset["size"])
    return result


def installed(root, tool):
    marker = tool.safe_target(root, VERSION)
    if marker.is_file():
        return json.loads(marker.read_bytes())["version"]
    if tool.safe_target(root, "app/live_preview.py").is_file():
        return "v1.5.0-preview.13"
    raise ValueError("此更新需要 preview.13 或更新版本。请下载完整包并安装到新目录。")


def inspect_patch(root, tool, data, expected):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = tool.verify(archive)["files"]
        if not {VERSION, "DLSS Studio.exe", "app/serve_local.py", "app/studio_update.py", "app/web/index.html"} <= files.keys():
            raise ValueError("更新包缺少必要文件。")
        metadata = json.loads(archive.read(VERSION))
    current = installed(root, tool)
    if metadata["version"] != expected or rank(expected) <= rank(current):
        raise ValueError("版本不匹配，已取消重复安装或降级。")
    requires = metadata["requires"]
    if not set(REQUIRED) <= requires.keys():
        raise ValueError("缺少运行环境校验信息。")
    for name, checksum in requires.items():
        path = tool.safe_target(root, name)
        if not path.is_file() or tool.digest(path) != checksum:
            raise ValueError("运行环境不匹配，请下载完整包安装到新目录。检查项 " + name)
    previous = json.loads(tool.safe_target(root, "manifest.json").read_bytes())
    for name in files:
        path = tool.safe_target(root, name)
        if path.exists() and previous.get(name, {}).get("sha256") != tool.digest(path):
            raise ValueError("本地文件已修改，已停止更新并保留修改。检查项 " + name)
    return files


def prepare(root, tool, version):
    release = discover(installed(root, tool))
    if release["version"] != version or not release["available"] or release.get("manual"):
        raise ValueError("发布版本有变化，请重新检查更新。")
    data = get(release["url"], release["size"])
    if len(data) != release["size"] or hashlib.sha256(data).hexdigest() != release["sha"]:
        raise ValueError("更新包 SHA-256 不匹配，已停止更新。")
    with zipfile.ZipFile(io.BytesIO(data)) as outer:
        if outer.namelist().count("patch.zip") != 1 or outer.getinfo("patch.zip").file_size > LIMIT:
            raise ValueError("更新格式不兼容，请下载完整包。")
        patch = outer.read("patch.zip")
    inspect_patch(root, tool, patch, version)
    sha = hashlib.sha256(patch).hexdigest()
    path = tool.safe_target(root, "updates/pending/" + sha + ".zip")
    path.parent.mkdir(parents=True, exist_ok=True)
    tool.atomic_bytes(path, patch)
    return sha


def postcheck(root, tool, files):
    for name, info in files.items():
        path = tool.safe_target(root, name)
        if tool.digest(path) != info["sha256"]:
            raise ValueError("安装校验失败 " + name)
        if name.endswith(".py"):
            compile(path.read_bytes(), name, "exec")
    subprocess.run([str(root / "runtime/python.exe"), "-B", "-X", "utf8", "-c",
                    "import fastapi, uvicorn, numpy, PIL, gpu_runtime, studio_layers, studio_update"],
                   cwd=root, timeout=45, check=True, creationflags=subprocess.CREATE_NO_WINDOW)


def apply(root, tool, path, sha, version):
    if path.stat().st_size > LIMIT:
        raise ValueError("更新文件过大。")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("更新文件校验失败。")
    tool.recover(root)
    files = inspect_patch(root, tool, data, version)
    revision = tool.apply_update(root, io.BytesIO(data))
    try:
        postcheck(root, tool, files)
    except Exception as exc:
        tool.rollback(root, revision)
        raise RuntimeError("安装后检查失败，已自动恢复原版本。") from exc


def latest_revision(root, tool):
    history = tool.safe_target(root, "updates/history")
    for folder in sorted(history.glob("*"), reverse=True):
        if re.fullmatch(r"\d+-[0-9a-f]{8}", folder.name):
            path = tool.safe_target(root, "updates/history/" + folder.name + "/rollback.json")
            if path.is_file() and json.loads(path.read_bytes()).get("status") == "applied":
                return folder.name
    return None


def wait_for_exit(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:  # Already exited.
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(ctypes.c_void_p(handle), 60000) != 0:
            raise TimeoutError("等待工作台退出超时，未安装更新。")
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def main(args):
    root = Path.cwd().resolve()
    sys.path.insert(0, str(root / "tools"))
    import incremental_update as tool
    if args[0] == "status":
        return {"current": installed(root, tool), "rollback": bool(latest_revision(root, tool))}
    if args[0] == "check":
        return discover(installed(root, tool))
    if args[0] == "prepare":
        return {"sha": prepare(root, tool, args[1])}
    if args[0] == "manual":
        apply(root, tool, Path(args[1]), args[2], args[3])
        return {"version": args[3]}
    if args[0] == "finish":
        wait_for_exit(int(args[1]))
        try:
            if args[2] == "rollback":
                revision = latest_revision(root, tool)
                if not revision:
                    raise ValueError("没有可用的回退记录。")
                tool.rollback(root, revision)
            else:
                if not re.fullmatch(r"[a-f0-9]{64}", args[2]):
                    raise ValueError("无效的更新摘要。")
                path = tool.safe_target(root, "updates/pending/" + args[2] + ".zip")
                apply(root, tool, path, args[2], args[3])
                path.unlink(missing_ok=True)
        finally:
            subprocess.Popen([str(root / "DLSS Studio.exe")], cwd=root, creationflags=subprocess.CREATE_NO_WINDOW)
        return {}
    raise ValueError("未知的更新操作。")


if __name__ == "__main__":
    try:
        result = main(sys.argv[1:])
    except Exception as exc:
        message = str(exc) or "更新失败，请重试或下载完整包。"
        if sys.argv[1] == "finish":
            ctypes.windll.user32.MessageBoxW(None, message, "DLSS Studio 更新", 0x10)
        else:
            print(json.dumps({"error": message}))
        sys.exit(1)
    if sys.stdout is not None:
        print(json.dumps(result))
