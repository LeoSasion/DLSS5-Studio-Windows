"""Rebuild the offline Windows x64 ZIP from the verified workspace dependencies."""
from pathlib import Path
import hashlib
import json
import shutil
import subprocess
import urllib.request
import zipfile
import argparse
from engine_build import MANIFEST, payload, verify_build

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "packaging" / "build"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--package", type=Path, default=BUILD / "DLSS-Studio-Portable")
parser.add_argument("--readme", type=Path, default=ROOT / "packaging/README-package.txt")
parser.add_argument("--workspace", type=Path, default=ROOT,
                    help="Prepared directory containing app/.venv, app/out and packaging/cache")
parser.add_argument("--engine-out", type=Path,
                    help="Use a separately compiled engine without replacing the active application")
args = parser.parse_args()
PACKAGE = args.package.resolve()
WORKSPACE = args.workspace.resolve()
INPUT = WORKSPACE / "app"
ENGINE = args.engine_out.resolve() if args.engine_out else ROOT / "source/out"
if not args.engine_out and not (ENGINE / MANIFEST).is_file():
    ENGINE = INPUT / "out"
try:
    engine_build = verify_build(ROOT, ENGINE)
except ValueError as exc:
    raise SystemExit(str(exc)) from exc
CACHE = WORKSPACE / "packaging" / "cache"
# This LGPL build uses NVENC API 13.0, which still works with R590 drivers.
FFMPEG_BUILD = "ffmpeg-N-124278-gcc3ca17127-win64-lgpl"
FFMPEG_URL = f"https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-04-30-13-44/{FFMPEG_BUILD}.zip"
FFMPEG_SHA256 = "bb2af8d24de9dd52bccfe2e48538a586c05d157b4498bffe67f09d7c3f168c98"
ARTIFACTS = ROOT / "outputs"
for path in (BUILD, CACHE, ARTIFACTS):
    path.mkdir(parents=True, exist_ok=True)
if PACKAGE.exists() and any(PACKAGE.iterdir()):
    raise SystemExit(f"Staging already exists; choose a fresh build directory: {PACKAGE}")
ffmpeg_archive = CACHE / f"{FFMPEG_BUILD}.zip"
if not ffmpeg_archive.exists():
    pending = ffmpeg_archive.with_suffix(".part")
    with urllib.request.urlopen(FFMPEG_URL, timeout=60) as response, pending.open("wb") as target:
        shutil.copyfileobj(response, target)
    if hashlib.sha256(pending.read_bytes()).hexdigest() != FFMPEG_SHA256:
        raise SystemExit("FFmpeg download differs from the published SHA-256")
    pending.replace(ffmpeg_archive)
if hashlib.sha256(ffmpeg_archive.read_bytes()).hexdigest() != FFMPEG_SHA256:
    raise SystemExit(f"FFmpeg archive differs from the published SHA-256: {ffmpeg_archive}")

PACKAGE.mkdir(exist_ok=True)

embedded = CACHE / "python-3.10.11-embed-amd64.zip"
if not embedded.exists():
    urllib.request.urlretrieve("https://www.python.org/ftp/python/3.10.11/python-3.10.11-embed-amd64.zip", embedded)
if hashlib.md5(embedded.read_bytes()).hexdigest() != "f1c0538b060e03cbb697ab3581cb73bc":
    raise SystemExit("Python archive differs from the official published checksum")
runtime = PACKAGE / "runtime"
with zipfile.ZipFile(embedded) as archive:
    archive.extractall(runtime)
(runtime / "python310._pth").write_text("python310.zip\n.\nLib\nLib/site-packages\n../app\nimport site\n", encoding="utf-8")
ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
shutil.copytree(INPUT / ".venv/Lib/site-packages", runtime / "Lib/site-packages",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "*.whl"))
# Python's embedded distribution omits distutils, used by some installed packages.
base = Path(json.loads(subprocess.check_output([str(INPUT / ".venv/Scripts/python.exe"), "-c", "import sys,json;print(json.dumps(sys.base_prefix))"], text=True)))
shutil.copytree(base / "Lib/distutils", runtime / "Lib/distutils", ignore=ignore)
app = PACKAGE / "app"
app.mkdir()
for file in (ROOT / "app").glob("*.py"):
    if not file.name.startswith("test_") and not file.name.endswith(".original.py"):
        shutil.copy2(file, app / file.name)
# One snapshot drives both the staged manifest and its selected runtime payloads.
components = json.loads((ROOT / "app/dlss5-components.json").read_text(encoding="utf-8"))
(app / "dlss5-components.json").write_text(json.dumps(components, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
shutil.copy2(ROOT / "app/requirements-installed.txt", app / "requirements-installed.txt")
shutil.copytree(ROOT / "app/web", app / "web", ignore=ignore)
# Ship only the runtimes selected by this build. Local component history and
# superseded DLLs stay available for rollback without inflating every release.
shutil.copytree(INPUT / "out", app / "out",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "dlss5", "nvngx_dlssnr.dll",
                                             "video2dlssnr.exe", "nvngx.dll_dlssnr.dll", "nvngx_vsr.dll", MANIFEST,
                                             "ffmpeg.exe", "ffprobe.exe", "nvidia-vfx", "nvidia-fruc"))
with zipfile.ZipFile(ffmpeg_archive) as archive:
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        with archive.open(f"{FFMPEG_BUILD}/bin/{name}") as source, (app / "out" / name).open("wb") as target:
            shutil.copyfileobj(source, target)
for name in engine_build["files"]:
    shutil.copy2(ENGINE / name, app / "out" / name)
if payload(app / "out") != engine_build["files"]:
    raise SystemExit("Engine payload changed during staging")
(app / "out" / MANIFEST).write_text(json.dumps(engine_build, indent=2) + "\n", encoding="utf-8")
for relative in sorted({entry["path"] for entry in components["profiles"].values()}):
    source = (INPUT / relative).resolve()
    if not source.is_relative_to((INPUT / "out/dlss5").resolve()) or source.name != "nvngx_dlssnr.dll":
        raise ValueError("Runtime manifest contains an invalid path")
    entry = next(value for value in components["profiles"].values() if value["path"] == relative)
    if source.stat().st_size != entry["bytes"] or hashlib.sha256(source.read_bytes()).hexdigest() != entry["sha256"]:
        raise ValueError("Runtime manifest integrity check failed")
    target = app / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
for name in ("uploads", "ui_out"):
    (app / name).mkdir()
(PACKAGE / "logs").mkdir()
licenses = PACKAGE / "licenses"
licenses.mkdir()
for name in ("LICENSE", "THIRD-PARTY-NOTICES.md"):
    shutil.copy2(ROOT / name, PACKAGE / name)
shutil.copy2(ROOT / "app/README.md", licenses / "video2dlssnr-README.md")
shutil.copy2(ROOT / "source/THIRD-PARTY-engine-LICENSE.txt", licenses / "engine-MIT-LICENSE.txt")
shutil.copy2(args.readme, PACKAGE / "使用说明.txt")
shutil.copy2(ROOT / "source/VIDEO-QUALITY.md", PACKAGE / "技术说明.md")
shutil.copy2(ROOT / "source/THIRD-PARTY-video-player-LICENSE.txt", licenses / "video-player-MIT-LICENSE.txt")
tools = PACKAGE / "tools"
tools.mkdir()
for name in ("incremental_update.py", "components.py"):
    shutil.copy2(ROOT / "packaging" / name, tools / name)
with zipfile.ZipFile(ffmpeg_archive) as archive:
    (licenses / "ffmpeg-upstream-license.txt").write_bytes(archive.read(f"{FFMPEG_BUILD}/LICENSE.txt"))
(licenses / "THIRD-PARTY.txt").write_text(f"""Bundled third-party components retain their respective notices and terms.
Engine attribution: https://github.com/DaniilSokolyuk/video2dlssnr; DLSS Studio modifications are built from the included source.
NVIDIA NGX / DLSS binaries retain their vendor terms; component identities are recorded in app/dlss5-components.json.
Python 3.10.11 x64: https://www.python.org/downloads/release/python-31011/
Python license: ../runtime/LICENSE.txt
Python package licenses: ../runtime/Lib/site-packages/*dist-info/
Phosphor icons: ../app/web/assets/icons/LICENSE
FFmpeg license and build options: ffmpeg-license.txt
FFmpeg source revision: https://github.com/FFmpeg/FFmpeg/tree/cc3ca17127
FFmpeg upstream build: {FFMPEG_URL}
FFmpeg archive SHA-256: {FFMPEG_SHA256}
This ZIP packages the existing project and its verified dependencies; it does not grant additional rights to third-party components.
""", encoding="utf-8")
result = subprocess.run([str(app / "out/ffmpeg.exe"), "-L"], capture_output=True, text=True, errors="replace")
(licenses / "ffmpeg-license.txt").write_text(result.stdout + result.stderr, encoding="utf-8")
from build_launchers import build_launchers
build_launchers(PACKAGE, ROOT, cache=CACHE)
(PACKAGE / "启动工作台.bat").write_bytes('@echo off\r\ncd /d "%~dp0"\r\nstart "" "DLSS Studio.exe"\r\n'.encode("ascii"))
# The small update can only be applied when the unchanged runtime matches.
import sys
sys.path.insert(0, str(ROOT / "app"))
from studio_update import REQUIRED, VERSION
version_path = PACKAGE / VERSION
metadata = json.loads(version_path.read_bytes())
components = json.loads((app / "dlss5-components.json").read_bytes())
required = set(REQUIRED) | {"app/" + v["path"] for v in components["profiles"].values()}
metadata["requires"] = {name: hashlib.sha256((PACKAGE / name).read_bytes()).hexdigest() for name in sorted(required)}
version_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
manifest = {}
for file in sorted(PACKAGE.rglob("*")):
    if file.is_file():
        manifest[file.relative_to(PACKAGE).as_posix()] = {"bytes":file.stat().st_size,"sha256":hashlib.sha256(file.read_bytes()).hexdigest()}
(PACKAGE / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"STAGED={PACKAGE}", flush=True)
print(f"FILES={len(manifest)} SIZE_MIB={sum(x['bytes'] for x in manifest.values())/1024**2:.1f}", flush=True)
