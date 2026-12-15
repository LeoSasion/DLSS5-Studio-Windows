"""Embed one complete portable ZIP in the no-elevation Windows installer."""
import argparse
from pathlib import Path
import os
import subprocess
import tempfile
import zipfile

from incremental_update import digest

HERE = Path(__file__).resolve().parent


def build_setup(archive, output):
    archive = archive.resolve(strict=True)
    output = output.resolve()
    if output.suffix.lower() != ".exe" or output == archive:
        raise ValueError("Specify a separate .exe output file")
    with zipfile.ZipFile(archive) as payload:
        names = payload.namelist()
        roots = {name.partition("/")[0] for name in names}
        if len(roots) != 1:
            raise ValueError("Expected one portable package folder")
        root = roots.pop()
        for name in ("DLSS Studio.exe", "manifest.json", "runtime/python.exe", "app/serve_local.py"):
            payload.getinfo(root + "/" + name)
        size = sum(item.file_size for item in payload.infolist())

    output.parent.mkdir(parents=True, exist_ok=True)
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        source = Path(work) / "WindowsSetup.cs"
        template = (HERE / source.name).read_text(encoding="utf-8")
        source.write_text(template.replace("PAYLOAD_SHA256", digest(archive)).replace(
            "PAYLOAD_SIZE", str(size)), encoding="utf-8")
        executable = Path(work) / "Setup.exe"
        subprocess.run([
            str(compiler), "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/codepage:65001",
            "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll",
            "/reference:System.IO.Compression.dll", "/reference:Microsoft.CSharp.dll",
            "/win32icon:" + str(HERE.parent / "app/web/assets/robot.ico"),
            "/win32manifest:" + str(HERE / "WindowsSetup.manifest"),
            "/resource:" + str(archive) + ",portable.zip", "/out:" + str(executable), str(source),
        ], check=True)
        executable.replace(output)
    checksum = digest(output)
    output.with_suffix(".exe.sha256").write_text(checksum + "  " + output.name + "\n", encoding="utf-8")
    print(f"{output.name}  {output.stat().st_size} bytes  {checksum}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build_setup(args.archive, args.output)
