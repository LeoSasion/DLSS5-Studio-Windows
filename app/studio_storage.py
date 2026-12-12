"""Atomic, portable job metadata. Media remains in the existing workspace folders."""
import json
import os
import logging
import math
import re
import shutil
import stat
from pathlib import Path


PATHS = ("path", "result_path", "preview_path", "thumbnail_path", "work_path", "stage_path", "source_preview_path")
ACTIVE = {"queued", "running", "pausing", "cancelling"}
RETAINED = ACTIVE | {"paused"}


def save(path, root, assets, jobs):
    base = root.resolve()
    ordinary = set()

    def relative_path(value):
        # Validate common parents once per serialization, never across saves.
        # Preserve the resolved-path check for junctions and symlinks.
        target = Path(value)
        if not target.is_absolute() or ".." in target.parts or not target.is_relative_to(base):
            return target.resolve().relative_to(base).as_posix()
        relative = target.relative_to(base)
        parent = str(base)
        for part in relative.parts:
            parent = os.path.join(parent, part)
            if parent in ordinary:
                continue
            try:
                info = os.lstat(parent)
            except FileNotFoundError:
                break
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return target.resolve().relative_to(base).as_posix()
            ordinary.add(parent)
        return relative.as_posix()

    def portable(record):
        item = dict(record)
        for key in PATHS:
            if item.get(key):
                item[key] = relative_path(item[key])
        return item

    temp = path.with_suffix(".json.tmp")
    backup = path.with_suffix(".json.bak")
    staging = path.with_suffix(".bak.tmp")
    try:
        with temp.open("w", encoding="utf-8") as out:
            # Encode one complete record at a time with the C encoder. Avoid
            # both tiny JSON token writes and a second full history in memory.
            encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
            out.write('{"version":2')
            for key, records in (("assets", assets), ("jobs", jobs)):
                out.write(',"' + key + '":[')
                for i, record in enumerate(records.values()):
                    if i:
                        out.write(",")
                    out.write(encode(portable(record)))
                out.write("]")
            out.write("}")
            out.flush()
            os.fsync(out.fileno())
        # Keep the last committed index. Do not touch it when opening a damaged
        # index in recovery mode or when serializing the new state failed.
        if path.is_file():
            shutil.copyfile(path, staging)
            staging.replace(backup)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
        staging.unlink(missing_ok=True)


def _restore(saved, kind, root, parents):
    if not isinstance(saved, dict) or not re.fullmatch(r"[0-9a-f]{32}", saved.get("id", "")):
        raise ValueError("任务标识无效")
    item = dict(saved)
    if kind == "assets":
        if item["kind"] not in {"image", "video"} or not isinstance(item["path"], str):
            raise ValueError("素材记录无效")
    elif item["status"] not in RETAINED | {"done", "error", "cancelled"}:
        raise ValueError("任务状态无效")
    elif not isinstance(item.get("settings", {}), dict) or not isinstance(item.get("asset_id"), str):
        raise ValueError("任务参数无效")
    for key in ("runtime", "metrics", "output_profile"):
        if key in item and not isinstance(item[key], dict):
            raise ValueError("任务详情无效")
    for key in ("source_asset_id", "name"):
        if item.get(key) is not None and not isinstance(item[key], str):
            raise ValueError("任务信息无效")
    for key in ("created_at", "queued_at", "finished_at"):
        if item.get(key) is not None and not math.isfinite(item[key]):
            raise ValueError("时间记录无效")
    resolved_paths = {}
    for key in PATHS:
        if item.get(key):
            raw = item[key]
            if raw not in resolved_paths:
                resolved_paths[raw] = (root / raw).resolve()
            resolved = resolved_paths[raw]
            allowed = parents["uploads" if key in {"path", "source_preview_path"} else "ui_out"]
            if not resolved.is_relative_to(allowed / item["id"]):
                raise ValueError("任务记录路径无效")
            item[key] = str(resolved)
    if kind == "assets" and not Path(item["path"]).is_file():
        return None
    if kind == "assets" and item.get("source_preview_path") and not Path(item["source_preview_path"]).is_file():
        item.update(preview_status="preparing", preview_url=None)
        item.pop("source_preview_path", None)
    if item.get("status") in ACTIVE:
        if item.get("queue_version") == 1 and item["status"] == "queued":
            item.update(message="已恢复等待队列。", phase="queued")
        elif item.get("resume_supported"):
            item.update(status="paused", message="上次处理已中断；继续后会复用已完成片段。", phase="paused", resumable=True)
        elif item.get("queue_version") == 1 and item["status"] != "cancelling":
            item.update(status="queued", message="上次图片处理已中断，已重新排队。", phase="queued")
        else:
            item.update(status="error", message="上次处理因服务退出而中断，请重新开始。", phase="interrupted")
    if item.get("status") == "done" and not Path(item.get("result_path", "")).is_file():
        item.update(status="error", message="结果文件已被移动或删除，请重新处理。", phase="missing")
        item.pop("download", None)
        item.pop("preview", None)
    return item


def _read(path, root):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("version") not in {1, 2}:
        raise ValueError("不支持的任务记录版本")
    parents = {name: (root / name).resolve() for name in ("uploads", "ui_out")}
    assets, jobs, rejected = {}, {}, 0
    for kind, target in (("assets", assets), ("jobs", jobs)):
        if not isinstance(value.get(kind), list):
            raise ValueError("缺少任务或素材列表")
        for saved in value[kind]:
            try:
                item = _restore(saved, kind, root, parents)
                if item is not None:
                    if item["id"] in target:
                        raise ValueError("重复记录")
                    target[item["id"]] = item
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError):
                rejected += 1
                logging.warning("Skipped malformed Studio %s record", kind, exc_info=True)
    return assets, jobs, rejected


def open_history(path, root):
    """Load usable rows for downloads. Never replay stale work or overwrite a damaged index."""
    backup = path.with_suffix(".json.bak")
    if not path.exists() and not backup.exists():
        return {}, {}, None
    warning = "任务索引异常，当前只读。请先备份素材和索引，检查 studio-state.json 和 studio-state.json.bak 后重启。"
    for candidate in (path, backup):
        try:
            assets, jobs, rejected = _read(candidate, root)
        except (OSError, ValueError, TypeError, RecursionError):
            logging.warning("Cannot read Studio index %s", candidate.name, exc_info=True)
            continue
        if candidate == backup or rejected:
            for job in jobs.values():
                if job.get("status") in ACTIVE:
                    job.update(status="paused", phase="recovery", message="索引只读，暂不执行任务。", resumable=False)
        if candidate == backup:
            return assets, jobs, "正在显示上一次备份。" + warning
        if rejected:
            return assets, jobs, f"已隔离 {rejected} 条异常记录。" + warning
        return assets, jobs, None
    return {}, {}, warning


def load(path, root):
    assets, jobs, warning = open_history(path, root)
    if warning:
        raise ValueError(warning)
    return assets, jobs
