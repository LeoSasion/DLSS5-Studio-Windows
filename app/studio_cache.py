"""Content-addressed task identities and private, immutable result reuse.

Every job owns its directory. Hard links save space without coupling directory
lifetimes: removing an old job cannot remove another job's result or segments.
"""
import hashlib
import bisect
import json
import os
import shutil
import stat
import uuid
from pathlib import Path


CACHE_SCHEMA = "studio-render-v3"
ENCODING_FIELDS = {"codec", "container", "cq", "bitrate", "bitrate_mode", "bit_depth",
                   "enc_preset", "audio", "prores_profile", "preserve_media", "frame_interpolation"}
IMAGE_FIELDS = {"layers", "layer_previews", "size", "style", "preset", "intensity", "local_structure", "local_tone", "skin",
                "global_tone", "detail", "color", "ui_correction", "auto_mask", "hdr",
                "protect_region", "protect_skin", "protect_highlights", "render_scale", "edge_aware"}
_timeline_cache = {}


def digest_file(path, check=None):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            if check:
                check()
            digest.update(block)
    return digest.hexdigest()


class CheckpointDigests:
    """Reuse a hash for an unchanged file, including hard links, in one operation."""

    def __init__(self, read=digest_file):
        self.read = read
        self.checked = {}

    @staticmethod
    def stamp(path):
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def __call__(self, path):
        path = Path(path)
        stamp = self.stamp(path)
        if stamp[1] and stamp in self.checked:
            return self.checked[stamp]
        value = self.read(path)
        if self.stamp(path) != stamp:
            raise OSError("校验期间文件已改变。")
        if stamp[1]:
            self.checked[stamp] = value
        return value


def source_fingerprint(item):
    """Rehash only when our private uploaded file's size or timestamp changed."""
    path = Path(item["path"])
    stat = path.stat()
    stamp = [stat.st_size, stat.st_mtime_ns]
    if item.get("fingerprint_stat") != stamp or not item.get("source_sha256"):
        item["source_sha256"] = digest_file(path)
        item["fingerprint_stat"] = stamp
    return item["source_sha256"]


def canonical_settings(settings, item, *, neural=False):
    values = settings.model_dump() if hasattr(settings, "model_dump") else dict(settings)
    for key in ("asset_id", "request_id", "source_asset_id", "frame_time", "diagnostic"):
        values.pop(key, None)
    # Old jobs and ordinary renders keep their exact cache keys.
    if not values.get("layer_previews") or item["kind"] != "image":
        values.pop("layer_previews", None)
    if values.get("layers"):
        # Top-level fields mirror the first layer for older clients.
        values["layers"] = [dict(layer) for layer in values["layers"]]
        for key in values["layers"][0]:
            values.pop(key, None)
        for layer in values["layers"]:
            if item["kind"] == "image":
                layer.pop("stability", None)
            if not layer.get("edge_aware") or layer.get("render_scale", 1) >= 1:
                layer.pop("edge_aware", None)
    else:
        values.pop("layers", None)
    if not values.get("edge_aware") or values.get("render_scale", 1) >= 1:
        values.pop("edge_aware", None)
    if not values.get("protect_subtitles"):
        values.pop("protect_subtitles", None)
    if item["kind"] == "image":
        values = {key: value for key, value in values.items() if key in IMAGE_FIELDS}
        if neural and not values.get("layers"):
            for key in ("detail", "color", "protect_region", "protect_skin", "protect_highlights", "edge_aware", "protect_subtitles"):
                values.pop(key, None)
    else:
        values.pop("hdr", None)  # Video transfer is detected from the source.
        if values.get("checkpoint_mode") == "auto":
            values.pop("checkpoint_mode", None)
        if not values.get("frame_interpolation"):
            values.pop("frame_interpolation", None)
        full = values.get("job_kind") != "clip"
        if full:
            values["clip_start"] = 0
            values["clip_duration"] = item.get("duration", 0)
        values.pop("job_kind", None)
        values.pop("bitrate_mode", None)  # The resolved bitrate is the effective setting.
        codec = values.get("codec", "")
        if codec.startswith("h264_"):
            values["bit_depth"] = 8
        if codec in {"prores", "ffv1"}:
            for key in ("cq", "bitrate", "enc_preset", "bit_depth"):
                values.pop(key, None)
        elif values.get("bitrate", 0) > 0:
            values.pop("cq", None)
        if not codec.endswith("_nvenc"):
            values.pop("enc_preset", None)
        if codec != "prores":
            values.pop("prores_profile", None)
        if neural:
            values = {key: value for key, value in values.items() if key not in ENCODING_FIELDS}
    return values


def render_keys(settings, item, runtime):
    source = source_fingerprint(item)
    def key(neural):
        value = {"schema": CACHE_SCHEMA, "source": source, "kind": item["kind"],
                 "runtime": runtime, "settings": canonical_settings(settings, item, neural=neural)}
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return key(False), key(True)


def processing_key(settings, item, runtime):
    """Coverage identity: same controls/environment, independent of selection.

    It is only for displaying processed spans; checkpoint reuse still needs the
    stricter range/temporal identity returned by ``render_keys``.
    """
    values = canonical_settings(settings, item, neural=True)
    if item["kind"] == "video":
        for key in ("clip_start", "clip_duration", "frames"):
            values.pop(key, None)
    value = {"schema": CACHE_SCHEMA, "source": source_fingerprint(item), "kind": item["kind"],
             "runtime": runtime, "settings": values}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def model_stage_key(settings, item, runtime):
    values = canonical_settings(settings, item, neural=True)
    values.pop("checkpoint_mode", None)
    if item["kind"] == "video":
        # The first decoded frame fixes the temporal history. The native cache
        # checks that a completed segment contains every requested frame.
        values.pop("clip_duration", None)
        values.pop("frames", None)
        values["clip_start"] = float(values["clip_start"])
    layers = values.get("layers", [])
    final = layers[-1] if layers else values
    for key in ("detail", "color", "stability", "protect_skin", "protect_highlights", "edge_aware"):
        final.pop(key, None)
    # Earlier composites feed subsequent models, including any shared masks.
    if len(layers) < 2:
        values.pop("protect_region", None)
        values.pop("protect_subtitles", None)
    value = {"schema": CACHE_SCHEMA, "source": source_fingerprint(item), "kind": item["kind"],
             "runtime": runtime, "settings": values}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def regular(path):
    path = Path(path)
    info = path.lstat()
    return not stat.S_ISLNK(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400)


def owned_path(root, relative):
    """A generated cache path may not traverse even an internal junction."""
    root, relative = Path(root).resolve(), Path(relative)
    if relative.is_absolute() or relative.drive or ".." in relative.parts:
        raise ValueError("任务缓存路径无效。")
    target = root
    for part in relative.parts:
        target = target / part
        if target.exists() or target.is_symlink():
            if not regular(target):
                raise ValueError("任务缓存目录包含符号链接或重解析点。")
    if not target.resolve().is_relative_to(root):
        raise ValueError("任务缓存路径越界。")
    return target


def link_or_copy(source, target, check=None):
    source, target = Path(source), Path(target)
    if not source.is_file() or not regular(source):
        raise ValueError("缓存不是普通文件")
    target.parent.mkdir(parents=True, exist_ok=True)
    if check:
        check()
    target.unlink(missing_ok=True)
    try:
        os.link(source, target)
    except OSError:
        if check is None:
            shutil.copy2(source, target)
            return
        # Hard links may be unavailable on a removable or network volume.
        # Never expose a partial copy if the user cancels mid-file.
        partial = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with source.open("rb") as src, partial.open("xb") as dest:
                for block in iter(lambda: src.read(4 * 1024**2), b""):
                    check()
                    dest.write(block)
            shutil.copystat(source, partial)
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)


def layer_preview(result, index):
    """Only a generated sibling of the final PNG can be a layer snapshot."""
    if not 0 <= index <= 4:
        raise ValueError("无效的中间层编号。")
    return Path(result).with_suffix(f".layer-{index}.png")


def clone_result(job, folder, check=None):
    """Return job-owned paths. No cache record ever references a foreign folder."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    paths = {}
    copied = {}
    for key in ("result_path", "preview_path", "thumbnail_path"):
        if not job.get(key):
            paths[key] = None
            continue
        source = Path(job[key])
        if not source.is_file():
            if key == "result_path":
                raise ValueError("缓存结果已失效")
            paths[key] = None
            continue
        if source not in copied:
            target = folder / source.name
            link_or_copy(source, target, check)
            copied[source] = target
        paths[key] = str(copied[source])
    if job.get("layer_sha256"):
        for i in map(int, job["layer_sha256"]):
            link_or_copy(layer_preview(job["result_path"], i), layer_preview(paths["result_path"], i), check)
        paths["layer_sha256"] = job["layer_sha256"].copy()
    return paths


def clone_timeline(root, source_id, target_id, check=None):
    """Give a reused video its own immutable PTS maps, without following links.

    Older results may have no maps. Leave any existing destination untouched
    unless a complete source map can be committed atomically.
    """
    copied = []
    for name in ("frame-map.json", "timeline.json"):
        staged = None
        try:
            source = owned_path(root, f"{source_id}/work/{name}")
            if not source.is_file():
                continue
            target = owned_path(root, f"{target_id}/work/{name}")
            if source == target:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            staged = owned_path(root, f"{target_id}/work/.{name}.{uuid.uuid4().hex}.tmp")
            link_or_copy(source, staged, check)
            staged.replace(target)
            copied.append(name)
        except (OSError, ValueError):
            continue
        finally:
            if staged is not None:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    pass
    return copied


def valid_result(job, check=None):
    path = Path(job.get("result_path", ""))
    try:
        if job.get("status") != "done" or not path.is_file() or not regular(path) or path.stat().st_size == 0:
            return False
        stat = path.stat()
        unchanged = job.get("result_stat") == [stat.st_size, stat.st_mtime_ns]
        if not unchanged and job.get("result_sha256") and digest_file(path, check=check) != job["result_sha256"]:
            return False
        settings = job.get("settings") or {}
        if settings.get("layer_previews"):
            hashes = job.get("layer_sha256")
            count = len(settings.get("layers") or [])
            if not isinstance(hashes, dict) or not 2 <= count <= 5:
                return False
            if set(hashes) - {"0"} != {str(i) for i in range(1, count)}:
                return False
            for key, digest in hashes.items():
                image = layer_preview(path, int(key))
                if not regular(image) or not image.is_file() or digest_file(image, check=check) != digest:
                    return False
        return True
    except (OSError, ValueError):
        return False


def _flat_segments(work):
    """One fresh directory enumeration, never a cross-request validity cache."""
    with os.scandir(work) as entries:
        files = set()
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            if os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes & 0x400:
                continue
            files.add(entry.name)
        return files


def checkpoint_coverage(work):
    """Only report committed, still-present segments within their owning work dir."""
    work = Path(work).resolve()
    try:
        value = json.loads((work / "checkpoint.json").read_text(encoding="utf-8"))
        spans = []
        segments = value.get("segments", [])
        # New checkpoints store sibling files. Avoid opening every segment just
        # to query its attributes. Nested paths from old checkpoints still need
        # the full ownership check (including ancestor junctions).
        siblings = _flat_segments(work) if segments else set()
        # An append job owns exactly one file. After publication the same
        # file lives at the fixed Studio result path outside the work dir.
        extent = None
        if (value.get("stream") or {}).get("append") and segments:
            name = segments[0]["path"]
            target = owned_path(work, name)
            if name not in siblings and value.get("sealed"):
                target = owned_path(work.parent, "result.mp4")
                if target.stat().st_size != value["sealed"]["bytes"]:
                    return {"ranges": []}
            if not target.is_file() or not regular(target):
                return {"ranges": []}
            extent = target.stat().st_size
            cursor = 0
        for segment in segments:
            if not segment.get("completed"):
                continue
            name = segment["path"]
            if extent is not None:
                if (name != segments[0]["path"] or segment.get("offset") != cursor
                        or segment["bytes"] <= 0 or cursor + segment["bytes"] > extent):
                    break
                cursor += segment["bytes"]
            elif name not in siblings:
                # Older indexes can contain nested names. A fresh ownership
                # check also covers Windows case variations.
                try:
                    path = owned_path(work, name)
                    if not path.is_file() or not regular(path):
                        continue
                except (OSError, ValueError):
                    continue
            start, end = float(segment["start"]), float(segment["end"])
            if 0 <= start < end:
                spans.append({"start": start, "end": end, "source_start": segment.get("source_start", start),
                              "source_end": segment.get("source_end", end), "frames": segment.get("frames", 0)})
        return {"render_key": value.get("application_render_key") or value.get("render_key"), "ranges": spans,
                "duration": value.get("duration", 0), "total_frames": value.get("total_frames", 0),
                "metrics": value.get("metrics", {})}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"ranges": []}


def timeline_window(work, time, count=5):
    """Return a bounded PTS window; full frame lists stay out of polling responses."""
    path = Path(work) / "frame-map.json"
    stat = path.stat()
    key = (str(path.resolve()), stat.st_size, stat.st_mtime_ns)
    value = _timeline_cache.get(key)
    if value is None:
        value = json.loads(path.read_text(encoding="utf-8"))
        _timeline_cache.clear()  # A seek needs one current map, not unbounded history.
        _timeline_cache[key] = value
    source, result = value.get("source_times", []), value.get("result_times", [])
    if not source or not result:
        return {"frames": [], "exact": False}
    at = min(len(source) - 1, bisect.bisect_left(source, time))
    if at and abs(source[at - 1] - time) <= abs(source[at] - time):
        at -= 1
    count = min(21, max(1, count))
    start = max(0, min(at - count // 2, len(source) - count))
    frames = []
    for index in range(start, min(len(source), start + count)):
        if len(source) == len(result):
            mapped = result[index]
        else:
            relative = source[index] - float(value.get("actual_start", source[0]))
            target = min(len(result) - 1, bisect.bisect_left(result, relative))
            if target and abs(result[target - 1] - relative) <= abs(result[target] - relative):
                target -= 1
            mapped = result[target]
        frames.append({"index": index, "source_time": source[index], "result_time": mapped})
    return {"frames": frames, "index": at, "total_frames": len(source),
            "actual_start": value.get("actual_start", source[0]), "timing": value.get("timing", "preserve"),
            "exact": len(source) == len(result) and value.get("timing", "preserve") == "preserve"}


def clone_work(source, target, render_key, check=None, *, allow_encoded=True):
    """Stage candidates only. The consumer validates their hashes before use."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if source == target:
        return False
    try:
        checkpoint = json.loads(owned_path(source, "checkpoint.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get("segments"), list):
        return False
    # Never hard-link a mutable append target into another job. Finished
    # exports can still be reused through the immutable result cache.
    stream = checkpoint.get("stream")
    if stream and (not allow_encoded or not isinstance(stream, dict) or stream.get("append")):
        return False
    if (checkpoint.get("application_render_key") or checkpoint.get("render_key")) != render_key:
        return False
    committed = []
    for segment in checkpoint.get("segments", []):
        if check:
            check()
        if not isinstance(segment, dict) or not segment.get("completed") or not segment.get("sha256"):
            continue
        try:
            payloads = [(segment["path"], segment["sha256"])]
            if segment.get("raw_path"):
                payloads.append((segment["raw_path"], segment.get("raw_sha256")))
            checked = []
            for relative, expected in payloads:
                original = owned_path(source, relative)
                destination = owned_path(target, relative)
                if not original.is_file() or not isinstance(expected, str) or len(expected) != 64:
                    raise ValueError("分段缓存信息无效")
                checked.append((original, destination))
            for original, destination in checked:
                if not destination.exists() or not original.samefile(destination):
                    link_or_copy(original, destination, check)
            committed.append(segment)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not committed:
        return False
    checkpoint["segments"] = committed
    target.mkdir(parents=True, exist_ok=True)
    # Timeline maps describe the immutable source, not the chosen encoder.
    for name in ("timeline.json", "frame-map.json"):
        original = source / name
        if original.is_file() and regular(original):
            link_or_copy(original, target / name, check)
    if check:
        check()
    temp = target / f"checkpoint.{uuid.uuid4().hex}.tmp"
    temp.write_text(json.dumps(checkpoint, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    temp.replace(target / "checkpoint.json")
    return True


def clone_neural_cache(source, target, check=None):
    """Raw NR caches verify their model key, per-frame input and payload in C++."""
    source, target = Path(source).resolve(), Path(target).resolve()
    original_root = source / "nr"
    if not original_root.is_dir() or not regular(original_root):
        return False
    copied = False
    for segment in original_root.glob("segment-*"):
        try:
            if not segment.is_dir() or not regular(segment):
                continue
            original = segment / "model.nrvc"
            if original.is_file() and regular(original):
                link_or_copy(original, target / original.relative_to(source), check)
                copied = True
        except OSError:
            continue
    original = source / "timeline.json"
    if copied and original.is_file() and regular(original):
        link_or_copy(original, target / original.name, check)
    return copied
