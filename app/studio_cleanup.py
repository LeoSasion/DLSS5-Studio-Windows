"""Cleanup planning scans an immutable list of owned directories, never the job registry."""
import hashlib
import json
import os
from operator import attrgetter
from pathlib import Path
import re
import stat

from studio_storage import RETAINED


def _redirected(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _files(folder, *, ordered=False, allow_missing=False):
    """Read each file's current metadata once. Never follow a link or junction.

    On Windows DirEntry.stat() omits link identities and can report stale sizes
    after a write through another hard link. Use lstat even for logical totals.
    Only the preview token requires sorted, files-before-subdirectories order.
    """
    pending = [os.fspath(folder)]
    while pending:
        base = pending.pop()
        try:
            # Check at descent, not just when the parent was enumerated.
            info = os.lstat(base)
            if _redirected(info) or not stat.S_ISDIR(info.st_mode):
                continue
            with os.scandir(base) as stream:
                entries = sorted(stream, key=attrgetter("name")) if ordered else stream
                children = []
                for item in entries:
                    try:
                        info = os.lstat(item.path)
                    except FileNotFoundError:
                        if allow_missing:
                            continue
                        raise
                    if _redirected(info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        children.append(item.path)
                    else:
                        yield item.path, info
            pending.extend(reversed(children))
        except FileNotFoundError:
            if not allow_missing:
                raise


def folder_files(folder):
    for path, _ in _files(folder, ordered=True, allow_missing=True):
        yield Path(path)


def folder_bytes(folder):
    # A renderer may rename a partial file while statistics are being read.
    return sum(info.st_size for _, info in _files(folder, allow_missing=True))


def scope(request, jobs, assets, leases, active_assets, now):
    """Capture only cleanup-relevant state. Call with the registry lock held."""
    keep_jobs = set(request.keep_job_ids) | leases
    keep_assets = set(request.keep_asset_ids) | active_assets
    for key, job in jobs.items():
        if (job["status"] in RETAINED or job.get("favorite") or
                not request.include_results and (job["status"] == "done" or job.get("resume_supported") and job["status"] == "error")):
            keep_jobs.add(key)
        if key in keep_jobs:
            keep_assets.update([job.get("asset_id"), job.get("source_asset_id")])
    for key, asset in assets.items():
        if asset.get("preview_status") == "preparing" or now - (asset.get("created_at") or 0) < 3600:
            keep_assets.add(key)
    records = {}
    for key, job in jobs.items():
        if key in keep_jobs:
            continue
        asset_id = job.get("source_asset_id") or job.get("asset_id")
        name = job.get("name") or assets.get(asset_id, {}).get("name") or "未完成或旧版文件"
        records[("output", key)] = ("result" if job["status"] == "done" else "temporary", name)
    for key, asset in assets.items():
        if key not in keep_assets:
            records[("upload", key)] = ("asset", asset.get("name") or "未命名素材")
    return records, keep_jobs, keep_assets


def scan(snapshot, outputs, uploads, include_results):
    """Exclude unindexed folders, reparse points and resumable checkpoints by default."""
    records, keep_jobs, keep_assets = snapshot
    candidates, payloads = [], {}
    protected = 0
    signature = hashlib.sha256()
    ordered = sorted(records.items())
    for directory, parent, keep in (("output", outputs, keep_jobs), ("upload", uploads, keep_assets)):
        resolved_parent = parent.resolve()
        for folder in parent.iterdir():
            if (folder.name in keep or (directory, folder.name) in records
                    or not re.fullmatch(r"[0-9a-f]{32}", folder.name)):
                continue
            info = os.lstat(folder)
            if _redirected(info) or not stat.S_ISDIR(info.st_mode) or folder.resolve().parent != resolved_parent:
                continue
            protected += 1
        for (section, key), (kind, name) in ordered:
            if section != directory or not re.fullmatch(r"[0-9a-f]{32}", key):
                continue
            folder = parent / key
            try:
                info = os.lstat(folder)
            except FileNotFoundError:
                missing = True
            else:
                missing = False
                if _redirected(info) or not stat.S_ISDIR(info.st_mode) or folder.resolve().parent != resolved_parent:
                    continue
            entry = {"id": key, "kind": kind, "name": name, "bytes": 0,
                     "logical_bytes": 0, "record_only": missing}
            if missing:
                entry["name"] += "（仅移除记录）"
            else:
                # scandir preserves the supplied folder prefix in each entry.path.
                prefix = len(os.fspath(folder)) + 1
                for path, info in _files(folder, ordered=True):
                    entry["logical_bytes"] += info.st_size
                    identity = (info.st_dev, info.st_ino)
                    signature.update(json.dumps([section, key, path[prefix:], identity,
                                                  info.st_size, info.st_mtime_ns, info.st_nlink]).encode())
                    group = payloads.setdefault(identity, {"count": 0, "links": info.st_nlink, "bytes": info.st_size})
                    group.update(count=group["count"] + 1, entry=entry)
            candidates.append(entry)
    for group in payloads.values():
        if group["count"] >= group["links"]:
            group["entry"]["bytes"] += group["bytes"]
    signature.update(json.dumps([include_results, candidates], sort_keys=True).encode())
    counts = {kind: sum(i["kind"] == kind for i in candidates) for kind in ("temporary", "asset", "result")}
    return {"items": candidates, "bytes": sum(i["bytes"] for i in candidates), "counts": counts,
            "protected_orphans": protected, "preview_token": signature.hexdigest()}


def reclaimable_bytes(folder):
    """Count only the final hard link. A sibling job may retain the same file."""
    groups = {}
    for _, info in _files(folder):
        entry = groups.setdefault((info.st_dev, info.st_ino), [0, info.st_nlink, info.st_size])
        entry[0] += 1
    return sum(size for count, links, size in groups.values() if count >= links)
