"""Wrap a verified application patch for manual and in-app installation."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

from incremental_update import create, digest

HERE = Path(__file__).resolve().parent


def build(package, output):
    package = package.resolve(strict=True)
    output = output.resolve()
    version = json.loads((package / "app/web/version.json").read_bytes())
    tag = version["version"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:-preview\.\d+)?", tag) or not version.get("requires"):
        raise ValueError("Please build the portable package first.")
    if output.name != "DLSS-Studio-" + tag + "-Update.zip":
        raise ValueError("The update filename must match the application version.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        patch = Path(work) / "patch.zip"
        files = create(package, patch)["files"]
        staged = json.loads((package / "manifest.json").read_bytes())
        if not all(staged.get(name) == info for name, info in files.items()):
            raise ValueError("Package changed after staging.")
        script = package / "app/studio_update.py"
        template = (HERE / "WindowsUpdate.cs").read_text(encoding="utf-8")
        for key, value in {"RELEASE_TAG": tag, "PATCH_SHA": digest(patch), "SCRIPT_SHA": digest(script),
                           "PYTHON_SHA": digest(package / "runtime/python.exe"),
                           "DLL_SHA": digest(package / "runtime/python310.dll"),
                           "TOOLS_SHA": digest(package / "tools/incremental_update.py")}.items():
            template = template.replace(key, value)
        source = Path(work) / "WindowsUpdate.cs"
        source.write_text(template, encoding="utf-8")
        exe = Path(work) / "DLSS Studio Update.exe"
        compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        subprocess.run([str(compiler), "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/codepage:65001",
                        "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll",
                        "/reference:System.Web.Extensions.dll", "/win32icon:" + str(package / "app/web/assets/robot.ico"),
                        "/win32manifest:" + str(HERE / "WindowsSetup.manifest"), "/out:" + str(exe), str(source)], check=True)
        with zipfile.ZipFile(output, "w") as archive:
            archive.write(exe, exe.name)
            archive.write(script, "install.py")
            archive.write(patch, patch.name)
            archive.writestr("升级说明.txt", ("\ufeffDLSS Studio " + tag + "\r\n"
                "适用于 preview.13 及之后的兼容版本。首次使用或版本更早，请下载 Setup.exe 或 Portable.zip。\r\n"
                "关闭工作台。将更新包完整解压到单独的文件夹，双击 DLSS Studio Update.exe。\r\n"
                "选择原来包含 DLSS Studio.exe 的文件夹。更新完成后，从原位置打开工作台。\r\n"
                "需要撤回时，打开桌面版的偏好设置，点击回退。安装中断请关闭应用，重新运行本更新包。\r\n").encode("utf-8"))
    sha = digest(output)
    output.with_suffix(".zip.sha256").write_text(sha + "  " + output.name + "\n", encoding="ascii")
    print(f"{output.name}  {output.stat().st_size} bytes  {sha}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.package, args.output)
