"""Content identities for rendering, independent of UI releases and install paths."""
import ctypes
import hashlib
import json
import os
import sys
import subprocess
import stat
import threading
import time
from pathlib import Path


PIPELINE_VERSION = "studio-render-6-fps-flow-bound-history"


def digest_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


# OTA metadata can be rewritten without changing the installed models.
OTA_CONFIGS = {"config/versions/1/files/nvngx_deny_list.txt",
               "config/versions/2/files/nvngx_server_config.txt"}
DRIVER_MAPPING = "config/versions/1/files/nvngx_mapping.json"


def pending_ota_only(previous, current):
    def signature(value):
        model = value.get("model", {})
        files = {(row["store"], entry["name"]): entry for row in model.get("stores", [])
                 if not row.get("unavailable") for entry in row.get("files", [])}
        blocked = any(row.get("unavailable") for row in model.get("stores", []))
        outside = {k: v for k, v in value.items() if k not in ("model", "digest", "cacheable")}
        blocked |= any(entry.get("unavailable") for entry in
                       value.get("renderer", []) + value.get("media_tools", []) + value.get("driver", []) +
                       [value.get("runtime", {})])
        return files, outside, blocked

    old, old_runtime, was_blocked = signature(previous)
    new, new_runtime, blocked = signature(current)
    unknown = [(key, file) for files in (old, new) for key, file in files.items() if file.get("unavailable")]
    pending = {key for key, _ in unknown}
    return bool(pending and not blocked and not was_blocked and old_runtime == new_runtime and
                old.keys() == new.keys() and
                all(store == 0 and name in OTA_CONFIGS and file.get("changing")
                    for (store, name), file in unknown) and
                all(old[key] == new[key] for key in new.keys() - pending))


def windows_file_version(path):
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes
        version = ctypes.WinDLL("version", use_last_error=True)
        version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                               wintypes.DWORD, ctypes.c_void_p]
        version.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                          ctypes.POINTER(ctypes.c_void_p),
                                          ctypes.POINTER(wintypes.UINT)]
        unused = wintypes.DWORD()
        size = version.GetFileVersionInfoSizeW(str(path), ctypes.byref(unused))
        if not size:
            return None
        data = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, data):
            return None
        pointer, length = ctypes.c_void_p(), wintypes.UINT()
        if not version.VerQueryValueW(data, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            return None
        fixed = ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD))
        if length.value < 16 or fixed[0] != 0xFEEF04BD:
            return None
        return ".".join(str(n) for n in (fixed[2] >> 16, fixed[2] & 0xffff,
                                         fixed[3] >> 16, fixed[3] & 0xffff))
    except (OSError, ValueError, AttributeError):
        return None


class RuntimeIdentity:
    def __init__(self, root, driver_paths=None, model_paths=None):
        self.root = Path(root).resolve()
        system = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32"
        self.driver_paths = list(driver_paths) if driver_paths is not None else [
            system / "nvcuda.dll", system / "nvapi64.dll"]
        self.model_paths = list(model_paths) if model_paths is not None else [
            Path(os.environ.get("ProgramData", "C:/ProgramData")) / "NVIDIA/NGX/models",
            self.root / "out/models"]
        self.lock = threading.RLock()
        self.checked = {}
        self.versions = {}
        self.capability_cache = {}

    @staticmethod
    def _stamp(info):
        # A replacement can keep both mtime and file length (notably during
        # upgrades). Check the underlying file ID as well as the timestamps.
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def file(self, path):
        path = Path(path)
        try:
            for _ in range(3):
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    return {"name": path.name, "missing": True}
                key = self._stamp(info)
                with self.lock:
                    cached = self.checked.get(path)
                    if cached is None or cached[0] != key:
                        value = hashlib.sha256()
                        # Reuse one block for large drivers, models and media tools.
                        block = memoryview(bytearray(max(65536, min(info.st_size, 1024 * 1024))))
                        with path.open("rb", buffering=0) as stream:
                            while count := stream.readinto(block):
                                value.update(block[:count])
                        if self._stamp(path.lstat()) != key:
                            continue
                        cached = self.checked[path] = (key, value.hexdigest())
                return {"name": path.name, "bytes": info.st_size, "sha256": cached[1]}
            return {"name": path.name, "unavailable": True, "changing": True}
        except OSError:
            return {"name": path.name, "unavailable": True}

    def file_version(self, path, identity):
        digest = identity.get("sha256")
        if not digest:
            return None
        with self.lock:
            cached = self.versions.get(path)
            if cached is None or cached[0] != digest:
                version = windows_file_version(path)
                if version is None:
                    return None
                cached = self.versions[path] = (digest, version)
            return cached[1]

    def driver_write_pending(self):
        """Check only the driver's update files, never the local model store."""
        if not self.model_paths:
            return False
        root = Path(self.model_paths[0])
        for name in (*OTA_CONFIGS, DRIVER_MAPPING):
            try:
                file = root / name
                if not file.stat().st_size:
                    return True
                if name == DRIVER_MAPPING:
                    # The updater can leave partial JSON as well as an empty file.
                    json.loads(file.read_text(encoding="utf-8-sig"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                return True
        return False

    def models(self):
        stores = []
        for index, path in enumerate(self.model_paths):
            path = Path(path)
            if not path.exists():
                continue
            files = []
            try:
                for file in sorted(path.rglob("*")):
                    if file.is_file() and not file.is_symlink():
                        for attempt in range(15):
                            if file.suffix.lower() == ".json":
                                try:
                                    before = file.stat()
                                    data = json.loads(file.read_text(encoding="utf-8-sig"))
                                    after = file.stat()
                                    if (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns):
                                        value = {"sha256": digest_json(data)}
                                        break
                                except (OSError, ValueError):
                                    pass
                            else:
                                value = self.file(file)
                                # These two NGX OTA tables advertise updates and are
                                # repeatedly truncated even while the installed models
                                # stay identical. Track presence and readability, not
                                # their contents. Keep hashing mappings, weights, local
                                # configs, renderer and driver binaries in full.
                                if (index == 0 and file.relative_to(path).as_posix() in OTA_CONFIGS
                                        and value.get("sha256")):
                                    value = {"ota_metadata": True}
                                    break
                                if value.get("bytes", 0) > 0:
                                    break
                            if attempt < 14:
                                time.sleep(.04)
                        else:
                            value = {"unavailable": True, "changing": True}
                        value["name"] = file.relative_to(path).as_posix()
                        files.append(value)
                stores.append({"store": index, "files": files})
            except OSError:
                stores.append({"store": index, "unavailable": True})
        stable = not any(store.get("unavailable") or any(file.get("unavailable")
                         for file in store.get("files", [])) for store in stores)
        return {"digest": digest_json(stores), "stores": stores, "stable": stable}

    def build(self, selection):
        drivers = []
        for path in self.driver_paths:
            item = self.file(path)
            item["version"] = self.file_version(path, item)
            drivers.append(item)
        renderer = [self.file(self.root / "out" / name) for name in (
            "video2dlssnr.exe", "nvngx.dll_dlssnr.dll", "nvngx_dlss.dll")]
        media_tools = [self.file(self.root / "out" / name) for name in ("ffmpeg.exe", "ffprobe.exe")]
        # UI files deliberately do not participate. Pixel/encoding changes do.
        pipeline = [self.file(self.root / name) for name in (
            "nr_video.py", "render_engine.py", "video_pipeline.py", "mp4_append.py", "video_quality.py", "nvidia_video.py",
            "studio_layers.py", "studio_stack_image.py")
            if (self.root / name).is_file()]
        runtime = self.file(selection.dll_dir / "nvngx_dlssnr.dll")
        runtime["file_version"] = self.file_version(selection.dll_dir / "nvngx_dlssnr.dll", runtime)
        runtime["default_nr_preset"] = getattr(selection, "nr_preset", 0)
        identity = {"identity_schema": 1, "pipeline": PIPELINE_VERSION,
                    "renderer": renderer, "optional_vsr": self.file(self.root / "out/nvngx_vsr.dll"),
                    "media_tools": media_tools, "processing": pipeline,
                    "runtime": runtime, "driver": drivers, "model": self.models(),
                    "gpu": {"luid": selection.luid, "profile": selection.profile,
                            "name": selection.name}}
        import nvidia_video
        identity["nvidia_video"] = [self.file(self.root / path.relative_to(nvidia_video.RUNTIME.parent.parent))
                                    for path in nvidia_video.effect_files("vfg")[1:] + nvidia_video.effect_files("fruc")]
        identity["cacheable"] = identity["model"]["stable"] and not any(
            item.get("unavailable") for item in renderer + media_tools + drivers + [runtime])
        identity["digest"] = digest_json(identity)
        return identity

    def capabilities(self):
        exe = self.root / "out/video2dlssnr.exe"
        key = self.file(exe).get("sha256")
        with self.lock:
            if key not in self.capability_cache:
                value = {}
                try:
                    process = subprocess.run([str(exe), "--nr-capabilities"], capture_output=True,
                        text=True, encoding="utf-8", timeout=10,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    if process.returncode == 0:
                        value = json.loads(process.stdout.strip())
                        if not isinstance(value, dict) or value.get("renderer") != "dlss-studio-native":
                            value = {}
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
                self.capability_cache[key] = value
            return dict(self.capability_cache[key])
