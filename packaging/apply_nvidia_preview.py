"""Apply the Windows preview update inside a fresh v1.4.0 portable directory."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import urllib.request
import zipfile


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def checked_path(root, name):
    """Resolve only ordinary package paths, including on a retry after interruption."""
    path = root / name
    if not path.is_relative_to(root) or path.resolve() != path:
        raise SystemExit(f"Unexpected update path: {name}")
    for part in path.relative_to(root).parts:
        root = root / part
        if part == ".." or root.is_symlink() or (root.exists() and getattr(root.lstat(), "st_file_attributes", 0) & 0x400):
            raise SystemExit(f"Unexpected update path: {name}")
    return path


@contextlib.contextmanager
def update_lock(root):
    # This script runs standalone on a v1.4 installation with an older updater.
    updates = checked_path(root, "updates")
    updates.mkdir(exist_ok=True)
    with checked_path(updates, ".update.lock").open("a+b") as stream:
        if os.fstat(stream.fileno()).st_nlink != 1:
            raise SystemExit("Unexpected update lock file.")
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit("Close DLSS Studio and any other updater first.") from exc
        for file in (updates / "history").glob("*/rollback.json"):
            if json.loads(file.read_text(encoding="utf-8")).get("status") in ("prepared", "rolling_back"):
                raise SystemExit("Recover the interrupted application update before installing this preview.")
        yield


def update_manifest(root, stage, replacements, expected):
    # Only the local manifest can supply unchanged entries. Never accept an
    # entire manifest from a patch or delete old runtime files absent from it.
    manifest = checked_path(root, "manifest.json")
    if not manifest.exists():
        return
    entries = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(entries, dict):
        raise SystemExit("Invalid portable manifest.")
    for target, source in replacements.items():
        name = target.relative_to(root).as_posix()
        entries[name] = {"bytes": source.stat().st_size, "sha256": expected[name]}
    staged = stage / "manifest.json"
    staged.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    replacements[manifest] = staged
    expected["manifest.json"] = digest(staged)


def install(root, patch, replacements, expected):
    marker = checked_path(patch, ".installing")
    current = {target.relative_to(root).as_posix(): digest(target) if target.exists() else None
               for target in replacements}
    if marker.exists():
        record = json.loads(marker.read_text(encoding="utf-8"))
        if record.get("after") != expected:
            raise SystemExit("Complete the pending preview with the same patch before changing versions.")
        for name, value in current.items():
            if value not in (record["before"][name], expected[name]):
                raise SystemExit(f"File changed since the interrupted update: {name}")
    else:
        # Publish the complete recovery plan before replacing the first live file.
        with tempfile.NamedTemporaryFile(dir=patch, mode="w", encoding="utf-8", delete=False) as stream:
            pending = Path(stream.name)
            json.dump({"before": current, "after": expected}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(marker)
    # Install the startup guard first when upgrading from an older release.
    for target in sorted(replacements, key=lambda t: t != root / "app/serve_local.py"):
        name = target.relative_to(root).as_posix()
        checked_path(root, name)
        if current[name] == expected[name]:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            staged = Path(stream.name)
        try:
            shutil.copy2(replacements[target], staged)
            if digest(staged) != expected[name]:
                raise SystemExit(f"Staged file changed: {name}")
            staged.replace(target)
        except PermissionError as exc:
            raise SystemExit(f'Cannot replace {target.name}. Close DLSS Studio and rerun the update.') from exc
        finally:
            staged.unlink(missing_ok=True)
    marker.unlink()


def allowed(name):
    parts = Path(name).parts
    if not parts or Path(name).as_posix() != name or any(
            part == ".." or ":" in part or part.rstrip(" .") != part for part in parts):
        return False
    return (len(parts) == 2 and parts[0] == "app" and name.endswith(".py")
            or parts[:2] == ("app", "web") and len(parts) >= 3
            or len(parts) == 2 and parts[0] == "licenses" and name.endswith(".txt")
            or name in ("DLSS Studio.exe", "使用说明.txt", "技术说明.md", "app/out/ffmpeg.exe", "app/out/ffprobe.exe",
                        "launcher-source/DesktopShell.cs", "launcher-source/StudioService.cs",
                        "tools/components.py", "tools/incremental_update.py",
                        "app/out/video2dlssnr.exe", "app/out/nvngx.dll_dlssnr.dll", "app/out/engine-build.json"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ffmpeg-archive', type=Path, help='Use an already downloaded pinned FFmpeg ZIP')
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    patch = checked_path(root, 'preview-update')
    spec = json.loads(checked_path(patch, 'patch.json').read_text(encoding='utf-8'))
    expected_files = spec["files"].copy()
    if (not all(allowed(name) for name in expected_files)
            or len(expected_files) != len(set(name.casefold() for name in expected_files))):
        raise SystemExit("Protected, conflicting or unsupported preview destination.")
    for name, expected in spec['base'].items():
        original = checked_path(root, name)
        if (not original.resolve().is_relative_to(root) or not original.is_file()
                or digest(original) not in (expected, spec['files'].get(name))):
            raise SystemExit(f'Expected a v1.4.0 portable copy or a previous run of this update: {name}')
    with tempfile.TemporaryDirectory(prefix='stage-', dir=patch) as directory:
        stage = Path(directory)
        archive = args.ffmpeg_archive
        if archive is None:
            archive = stage / 'ffmpeg.zip'
            print('Downloading the fixed LGPL FFmpeg build...', flush=True)
            with urllib.request.urlopen(spec['ffmpeg']['url'], timeout=60) as response, archive.open('wb') as output:
                shutil.copyfileobj(response, output)
        if digest(archive) != spec['ffmpeg']['sha256']:
            raise SystemExit('FFmpeg archive SHA-256 does not match. The portable files were not changed.')
        media = spec['ffmpeg']['paths']
        if not set(media) <= ({"app/out/ffmpeg.exe", "app/out/ffprobe.exe"} & expected_files.keys()):
            raise SystemExit("Invalid FFmpeg targets.")
        with zipfile.ZipFile(archive) as z:
            for name, member in media.items():
                with z.open(member) as source, (stage / Path(name).name).open('wb') as output:
                    shutil.copyfileobj(source, output)
        replacements = {}
        for name, expected in expected_files.items():
            source = stage / Path(name).name if name in media else checked_path(patch, 'files/' + name)
            target = checked_path(root, name)
            if not source.is_file() or digest(source) != expected:
                raise SystemExit(f'Update file did not pass verification: {name}')
            replacements[target] = source
        with update_lock(root):
            update_manifest(root, stage, replacements, expected_files)
            install(root, patch, replacements, expected_files)
    print('Preview update installed. Open DLSS Studio.exe.', flush=True)


if __name__ == '__main__':
    main()
