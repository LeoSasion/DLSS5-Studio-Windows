"""Build a validated SDR display proxy without modifying the HDR source."""
import math
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import nr_video
import render_engine as engine
import studio_cache


class DisplayError(RuntimeError):
    """A preview failure with a safe, actionable message for the workstation."""


def defer_display(info, profile):
    """Completed append jobs can be compared immediately, one window at a time."""
    return profile.get("checkpoint_mode") == "append" and (info.get("duration") or 0) >= 300


def source_still(source, seconds, runner):
    """One disposable SDR frame while the seekable source proxy is being prepared."""
    info = nr_video.probe(engine.find_tool("ffprobe"), str(source))
    fps = max(.001, info["fps"])
    seek = min(seconds, max(0, info["duration"] - 1 / fps))
    if not info["vfr"]:
        # An accurate input seek otherwise advances to the following frame.
        origin = info["start_time"] - info["format_start_time"]
        seek = max(0, origin + math.floor((seek - origin + .000001) * fps) / fps - .000001)
    filters = engine.preview_filters(info, 1280, 720)
    if info["sample_aspect_ratio"] != "1:1":
        filters.append("scale=1280:720:force_original_aspect_ratio=decrease:reset_sar=1")
    # Deeper seeks decode a full GOP. Bound parallelism alongside the proxy encoder.
    threads = min(8, os.cpu_count() or 2) if seek > 0 else 2
    command = [engine.find_tool("ffmpeg"), "-nostdin", "-v", "error", "-threads", str(threads),
               "-filter_threads", "2", "-ss", f"{seek:.6f}", "-i", str(source),
               "-map", f"0:v:{info['video_ordinal']}", "-an", "-frames:v", "1", "-vf", ",".join(filters),
               "-c:v", "png", "-threads", "1", "-compression_level", "1", "-pix_fmt", "rgb24",
               "-f", "image2pipe", "pipe:1"]
    process = runner.start(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    data, _ = process.communicate(timeout=12)
    runner.check()
    return data if process.returncode == 0 and data.startswith(b"\x89PNG\r\n\x1a\n") else None


def build_result(source, target, runner, nvenc, progress, info=None):
    """Publish a verified browser copy only. Never open the master for writing."""
    if info is None:
        info = nr_video.probe(engine.find_tool("ffprobe"), str(source))
    runner.check()
    duration = info.get("duration") or 0
    required = (256 << 20) + duration * 1_200_000
    if shutil.disk_usage(target.parent).free < required:
        raise DisplayError(f"生成整片预览需要约 {required / 1024**3:.1f} GB 可用空间。成片仍可下载。")
    temporary = target.with_name("display-" + uuid.uuid4().hex + ".partial.mp4")
    try:
        stamp = studio_cache.CheckpointDigests.stamp(source)
        generated = engine.make_preview(str(source), runner=runner, nvenc=nvenc, info=info,
                                        progress=progress, destination=str(temporary))
        runner.check()
        if not generated or not temporary.is_file() or not temporary.stat().st_size:
            raise DisplayError("预览编码失败。可以重试或直接下载成片。")
        proxy = nr_video.probe(engine.find_tool("ffprobe"), str(temporary))
        tolerance = max(.1, 2 / max(info.get("fps") or 1, 1))
        if (proxy.get("video_codec") != "h264" or proxy.get("trc") != "bt709"
                or abs((proxy.get("duration") or 0) - duration) > tolerance
                or studio_cache.CheckpointDigests.stamp(source) != stamp):
            raise DisplayError("预览格式、时长或成片校验失败。已保留原文件。")
        runner.check()
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def playback(source, target, runner, nvenc):
    """Make a disposable, muted comparison stream. The download is never replaced."""
    probe = engine.find_tool("ffprobe")
    info = nr_video.probe(probe, str(source))
    duration = info.get("duration", 0)
    if (not duration or info["w"] <= 1280 and info["h"] <= 720
            or shutil.disk_usage(target.parent).free < (512 << 20) + duration * 1_500_000):
        return False
    temporary = target.with_name("playback-" + uuid.uuid4().hex + ".partial.mp4")
    try:
        generated = engine.make_preview(str(source), runner=runner, nvenc=nvenc,
                                        destination=str(temporary), playback=True)
        runner.check()
        if not generated:
            return False
        proxy = nr_video.probe(probe, str(temporary))
        # A muted stream can lose the leading gap when audio starts earlier.
        # Keep the full preview if the two clocks would then have different origins.
        start = info["start_time"] - info["format_start_time"]
        proxy_start = proxy["start_time"] - proxy["format_start_time"]
        if (abs(start - proxy_start) > .002
                or proxy["w"] > 1280 or proxy["h"] > 720 or proxy.get("video_codec") != "h264"
                or abs(proxy.get("duration", 0) - duration) > max(.1, 2 / max(info.get("fps") or 1, 1))
                # In containers without nb_frames, probe estimates the count
                # from nominal fps and marks VFR. It is not an exact count.
                or (not info.get("vfr") and info.get("frames") and proxy.get("frames")
                    and info["frames"] != proxy["frames"])):
            return False
        runner.check()
        temporary.replace(target)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def build(item, uploads, runner, nvenc=False, progress=None):
    folder = studio_cache.owned_path(uploads, item["id"])
    final = studio_cache.owned_path(uploads, item["id"] + "/source_preview.mp4")
    temporary = studio_cache.owned_path(uploads, item["id"] + "/source_preview." + uuid.uuid4().hex + ".partial.mp4")
    try:
        generated = engine.make_preview(item["path"], runner=runner, nvenc=nvenc,
                                        progress=progress, destination=str(temporary))
        runner.check()
        if not generated or not temporary.is_file() or temporary.stat().st_size == 0:
            raise RuntimeError("无法生成原片的 SDR 显示预览；高精度原片仍保留，可重试。")
        info = nr_video.probe(engine.find_tool("ffprobe"), str(temporary))
        if info["w"] < 1 or info["h"] < 1 or info.get("trc") in {"smpte2084", "arib-std-b67"}:
            raise RuntimeError("原片显示预览未通过 SDR 格式验证。")
        tolerance = max(.25, 2 / max(float(item.get("fps") or 1), 1))
        if item.get("duration") and abs(info.get("duration", 0) - item["duration"]) > tolerance:
            raise RuntimeError("原片显示预览与源视频时长不一致，原片仍保留。")
        runner.check()
        temporary.replace(final)
        return {"preview_status": "ready", "source_preview_path": str(final),
                "preview_url": f"/api/assets/{item['id']}/preview", "preview_message": "SDR 显示预览已准备好。",
                "preview_width": info["w"], "preview_height": info["h"], "preview_progress": 100}
    finally:
        temporary.unlink(missing_ok=True)
