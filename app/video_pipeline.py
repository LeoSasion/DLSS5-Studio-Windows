"""Timestamp-preserving, bounded video checkpoints shared by Studio and the CLI.

Streamed segments are encoded during enhancement and remuxed without a second encode.
Lossless RGB checkpoints remain available for interpolation and later re-encoding.
Source PTS is restored before segment muxing instead of invented from a nominal
frame rate. Checkpoints are committed only after frame-count/hash validation.
"""
from __future__ import annotations

import bisect
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import errno
from fractions import Fraction
from functools import lru_cache
import hashlib
from itertools import pairwise
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import mp4_append
import nr_video as nv
import nvidia_video
from process_runner import FFMPEG_PROGRESS_ARGS, FFmpegProgress
from runtime_identity import RuntimeIdentity, digest_json
from studio_cache import CheckpointDigests

PIPELINE_VERSION = "studio-video-pts16-v4b-overlap"
PAUSED = 75
EXPORT_PARTIAL_PREFIX = ".dlss-export-"
CREATE_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MIN_INTERPOLATION_FREE_BYTES = 1024**3
_REPLACE_RETRY_DELAYS = (.02, .04, .08, .16, .32, .5, .5, .5, .5, .5)


def digest(path, progress=None):
    value = hashlib.sha256()
    total=Path(path).stat().st_size
    processed,last=0,time.monotonic()
    block = memoryview(bytearray(min(4 * 1024**2, max(1, total))))
    with Path(path).open("rb") as source:
        while size := source.readinto(block):
            value.update(block[:size])
            processed+=size
            if progress and time.monotonic()-last>=1:
                progress(processed,total)
                last=time.monotonic()
    return value.hexdigest()


def checkpoint_reader():
    """Report progress both for a single large file and many small segments."""
    last = 0.0

    def report(done, total):
        nonlocal last
        now = time.monotonic()
        if now - last >= 1:
            emit("NRINFO", {"phase": "checkpoint_hash", "bytes": done, "total_bytes": total})
            last = now

    def read(path):
        report(0, path.stat().st_size)
        return digest(path, progress=report)

    return CheckpointDigests(read)


def cli_runtime_identity(args):
    """Match the native search locations when Studio hasn't supplied its identity."""
    from gpu_runtime import enumerate_adapters

    engine_dir = Path(args.exe).resolve().parent
    dll_dir = Path(args.dll_dir or engine_dir).resolve()
    identity = RuntimeIdentity(engine_dir.parent)
    adapters = [a for a in enumerate_adapters() if not a["software"]
                and (args.adapter < 0 or args.adapter == a["index"])]
    if not adapters or not all(a.get("luid") for a in adapters):
        raise ValueError("无法确认渲染显卡。")
    # Bind default adapter selection to the ordered DXGI list, not a CUDA index.
    required = [dll_dir / "nvngx_dlssnr.dll", engine_dir / "nvngx.dll_dlssnr.dll",
                *identity.driver_paths, Path(__file__), Path(nv.__file__), Path(mp4_append.__file__)]
    search = dict.fromkeys((dll_dir, engine_dir, engine_dir.parent, engine_dir.parent.parent, Path.cwd()))
    for name in ("nvngx_dlss.dll", "nvngx_vsr.dll", "nvofapi64.dll"):
        for folder in search:
            if (folder / name).is_file():
                required.append(folder / name)
    files = [identity.file(path) for path in required]
    models = identity.models()
    if not models["stable"] or not all(f.get("sha256") and f.get("bytes") for f in files):
        raise ValueError("运行组件或模型配置暂时无法确认。")
    return digest_json({"components": files, "models": models["digest"], "adapters": adapters,
                        "adapter": args.adapter, "luid": args._gpu_luid})


def atomic_json(path, value):
    path = Path(path)
    # A backend reader or antivirus can briefly deny rename/delete sharing on
    # Windows. Keep the committed record intact and retry only the atomic rename,
    # with a bounded 3.12-second backoff. Each writer owns a distinct temp file.
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    owned, committed, failure = False, False, None
    try:
        with temporary.open("x", encoding="utf-8") as target:
            owned = True
            target.write(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
            target.flush()
            os.fsync(target.fileno())
        for attempt in range(len(_REPLACE_RETRY_DELAYS) + 1):
            try:
                temporary.replace(path)
                committed = True
                return
            except OSError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == len(_REPLACE_RETRY_DELAYS):
                    raise
                time.sleep(_REPLACE_RETRY_DELAYS[attempt])
    except BaseException as exc:
        failure = exc
        raise
    finally:
        if owned and not committed:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                # Preserve the actual commit error. Never remove an old record
                # or another writer's file to manufacture a successful commit.
                if failure is not None and hasattr(failure, "add_note"):
                    failure.add_note(f"本次临时记录未能清理，原完成点未删除：{temporary} ({cleanup_error})")
                elif failure is None:
                    raise


def emit(kind, value):
    print(kind + " " + json.dumps(value, ensure_ascii=False, separators=(",", ":")), flush=True)


def checked(command, **kwargs):
    result = subprocess.run(command, creationflags=CREATE_FLAGS, capture_output=True, **kwargs)
    if result.returncode:
        error = result.stderr.decode("utf-8", "replace") if isinstance(result.stderr, bytes) else result.stderr
        raise RuntimeError((error or "视频工具执行失败。")[-5000:])
    return result


def probe_checkpoint(ffprobe, path):
    # Slice workers decode each frame in parallel without buffering several full RGB frames.
    result = checked([ffprobe, "-v", "error", "-threads", str(min(12, os.cpu_count() or 1)),
                      "-thread_type", "slice", "-count_frames", "-select_streams", "v:0",
                      "-show_entries", "stream=width,height,nb_read_frames,pix_fmt", "-of", "json", str(path)])
    if result.stderr:
        raise RuntimeError("无损中间文件解码校验失败：\n" + result.stderr.decode("utf-8", "replace")[-5000:])
    return json.loads(result.stdout)["streams"][0]


def high_precision(src):
    pixel = src.get("pix_fmt", "")
    return (src.get("bits", 0) > 8 or src.get("trc") in {"smpte2084", "arib-std-b67"}
            or bool(re.search(r"(?:9|10|12|14|16)(?:le|be)?$", pixel))
            or pixel.startswith(("rgb48", "rgba64", "gbrpf", "grayf")))


def working_primaries(src):
    if src.get("trc") not in {"smpte2084","arib-std-b67"}:
        return "bt709"
    primaries=src.get("primaries","unknown")
    if primaries=="unknown":
        return "bt2020"
    if primaries not in {"bt709","bt2020","smpte432"}:
        raise ValueError(f"HDR 色域 {primaries} 尚无经过验证的模型代理，请先转换为 BT.2020、BT.709 或 P3-D65。")
    return primaries


def owned_timeline_path(source):
    """Only application-owned generated upload folders receive a sidecar."""
    original=Path(source)
    resolved=original.resolve()
    uploads=(Path(__file__).resolve().parent/"uploads").resolve()
    if resolved.parent.parent!=uploads or not re.fullmatch(r"[0-9a-f]{32}",resolved.parent.name):
        return None
    if original.is_symlink() or original.parent.is_symlink():
        return None
    if os.name=="nt" and any(getattr(item.lstat(),"st_file_attributes",0)&0x400 for item in (original,original.parent)):
        return None
    return resolved.parent/"source.timeline.json"


def timeline_payload(timeline, source_hash, probe_hash):
    encoded=json.dumps(timeline,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    return {"version":1,"source_sha256":source_hash,"ffprobe_sha256":probe_hash,
            "timeline_sha256":hashlib.sha256(encoded).hexdigest(),"timeline":timeline}


def read_timeline_cache(path, source_hash, probe_hash):
    try:
        saved=json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(saved, dict) or saved.get("version")!=1 or saved.get("source_sha256")!=source_hash or saved.get("ffprobe_sha256")!=probe_hash:
            return None
        timeline=saved["timeline"]
        points=timeline["pts"]
        if not points or not isinstance(points,list) or any(not isinstance(p,(int,float)) or not math.isfinite(p) for p in points):
            return None
        if any(b<=a for a,b in pairwise(points)) or not math.isfinite(timeline["end"]) or timeline["end"]<=points[-1] or not math.isfinite(timeline["origin"]):
            return None
        if timeline_payload(timeline,source_hash,probe_hash)["timeline_sha256"]!=saved.get("timeline_sha256"):
            return None
        return timeline
    except (OSError,ValueError,KeyError,TypeError,OverflowError):
        return None


def hardware_pts_command(ffmpeg, path, stream):
    return [ffmpeg, "-v", "error", "-nostdin", "-xerror", "-err_detect", "explode", "-copyts", "-noautorotate",
            "-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", str(path),
            "-map", stream, "-fps_mode", "passthrough", "-enc_time_base", "demux",
            "-stats_enc_pre", "pipe:1", "-stats_enc_pre_fmt", "{pts} {tb}", "-f", "null", os.devnull]


def hardware_timeline(ffmpeg, path, src):
    """Decode long CFR sources on NVDEC without transferring frames to the CPU.

    Accept only a complete, exact sequence of presentation timestamps in the
    demuxer's time base. Any discrepancy defers to the general ffprobe scan.
    """
    if (src.get("video_codec") not in {"h264", "hevc"} or src.get("vfr", True)
            or src.get("frames", 0) < 240 or src["w"] * src["h"] < 1920 * 1080
            or src.get("start_time") != 0 or src.get("format_start_time") != 0
            or "mp4" not in src.get("format_name", "").split(",")):
        return None
    step = 1 / Fraction(src["rate"])
    end = round(float(step * src["frames"]), 6)
    # Preserve ffprobe's microsecond rounding even on exact half-way ties.
    if (step * 1_000_000).denominator % 2 == 0 or src.get("stream_duration") != end:
        return None
    command = hardware_pts_command(ffmpeg, path, f"0:{src['video_index']}")
    points = []
    last_report = time.monotonic()
    try:
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=errors, creationflags=CREATE_FLAGS) as process:
            try:
                for line in process.stdout:
                    ticks, base = line.split()
                    if not points:
                        time_base = base
                        stride = step / Fraction(base.decode("ascii"))
                        if stride.denominator != 1:
                            return None
                    if (base != time_base or len(points) >= src["frames"]
                            or int(ticks) != len(points) * stride.numerator):
                        return None
                    points.append(round(len(points) * step.numerator / step.denominator, 6))
                    if time.monotonic() - last_report >= 1:
                        emit("NRINFO", {"phase": "timeline_scan", "frames_scanned": len(points),
                                        "source_seconds": points[-1]})
                        last_report = time.monotonic()
                if process.wait(timeout=30) or errors.tell() or len(points) != src["frames"]:
                    return None
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, ValueError, ZeroDivisionError, subprocess.TimeoutExpired):
        return None
    return {"pts": points, "end": end, "origin": 0.0}


def source_timeline(ffprobe, path, src, *, report=True):
    """Stream timestamps from ffprobe, without retaining a full frame JSON tree."""
    # Decode every frame for presentation order, including reordered B-frames.
    # Skip deblocking only on the disposable timestamp scan, never on export.
    decode = ["-threads", str(min(12, os.cpu_count() or 1))]
    if src.get("video_codec") in {"h264", "hevc"}:
        decode += ["-skip_loop_filter", "all"]
    elif src.get("video_codec") == "ffv1":
        decode += ["-thread_type", "slice"]
    command = [ffprobe, "-v", "error", *decode, "-select_streams", str(src.get("video_index",0)), "-show_frames",
               "-show_entries", "frame=best_effort_timestamp_time,duration_time,pkt_duration_time",
               "-of", "compact=p=0:nk=0", str(path)]
    times = []
    # Browser media time and FFmpeg -ss are relative to the container start,
    # not necessarily the first video frame (audio can begin earlier).
    origin = src.get("format_start_time")
    last_report=time.monotonic()
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors,
                                   text=True, encoding="utf-8", creationflags=CREATE_FLAGS)
        try:
            for line in process.stdout:
                fields = dict(item.split("=", 1) for item in line.strip().split("|") if "=" in item)
                try:
                    stamp = float(fields["best_effort_timestamp_time"])
                except (KeyError, ValueError):
                    continue
                if not math.isfinite(stamp):
                    continue
                if origin is None:
                    origin = stamp
                relative = round(stamp - origin, 6)
                if times and relative <= times[-1]:
                    raise ValueError("视频帧时间戳不递增，请先修复时间戳或转换为固定帧率视频。")
                times.append(relative)
                last_fields = fields
                if report and time.monotonic()-last_report>=1:
                    emit("NRINFO",{"phase":"timeline_scan","frames_scanned":len(times),
                                    "source_seconds":round(stamp-src.get("format_start_time",0),3)})
                    last_report=time.monotonic()
            code = process.wait(timeout=30)
            if code:
                errors.seek(0)
                raise RuntimeError(errors.read().decode("utf-8", "replace")[-3000:])
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
                process.wait()
    if not times:
        raise ValueError("视频没有可读取的呈现时间戳。")
    try:
        duration = max(0.0, float(last_fields.get("duration_time") or last_fields.get("pkt_duration_time") or "0"))
    except ValueError:
        duration = 0.0
    last_duration = duration or (times[-1] - times[-2] if len(times) > 1 else 1 / src["fps"])
    # Some demuxers store the final packet's nominal duration even for VFR. The
    # stream's declared endpoint is useful only when it actually follows the frame.
    declared = src.get("stream_duration", 0)+max(0,src.get("start_time",origin)-origin) if src.get("stream_duration",0) else 0
    end = declared if times[-1] < declared <= times[-1] + max(1.0, last_duration * 4) else times[-1] + last_duration
    return {"pts": times, "end": round(end, 6), "origin": origin}


@lru_cache(maxsize=16)
def _timeline_lock(path):
    return threading.Lock()


@lru_cache(maxsize=2)
def _source_points(path, source_stamp, source_hash, ffprobe, probe_stamp, write_cache):
    """Read or build one validated map per file identity, independent of exports."""
    source_hash = source_hash or digest(path)
    probe_hash = digest(ffprobe)
    sidecar = owned_timeline_path(path)
    if sidecar is not None:
        timeline = read_timeline_cache(sidecar, source_hash, probe_hash)
        if timeline is not None:
            return timeline
    timeline = source_timeline(ffprobe, path, nv.probe(ffprobe, str(path)), report=False)
    if CheckpointDigests.stamp(path) != source_stamp or CheckpointDigests.stamp(ffprobe) != probe_stamp:
        raise OSError("读取时间轴时源视频或媒体工具已改变。")
    if write_cache and sidecar is not None:
        try:
            atomic_json(sidecar, timeline_payload(timeline, source_hash, probe_hash))
        except OSError:
            pass  # A read-only upload can still be inspected.
    return timeline


def source_timeline_window(item, time, count=21, *, write_cache=True):
    """Return at most 21 original PTS, even before a first render exists."""
    if not math.isfinite(time):
        raise ValueError("时间点无效。")
    tool = nv.find_tool("ffprobe")
    if not tool:
        raise ValueError("缺少 ffprobe，无法读取视频时间轴。")
    path, ffprobe = Path(item["path"]), Path(tool)
    with _timeline_lock(path):
        stamp = CheckpointDigests.stamp(path)
        known = item.get("source_sha256") if item.get("fingerprint_stat") == list(stamp[2:4]) else None
        timeline = _source_points(path, stamp, known, ffprobe, CheckpointDigests.stamp(ffprobe), write_cache)
    pts = timeline["pts"]
    at = min(len(pts) - 1, bisect.bisect_left(pts, time))
    if at and abs(pts[at - 1] - time) <= abs(pts[at] - time):
        at -= 1
    count = min(21, max(1, count))
    first = max(0, min(at - count // 2, len(pts) - count))
    return {"frames": [{"index": i, "source_time": pts[i]} for i in range(first, min(len(pts), first + count))],
            "index": at, "exact": True, "total_frames": len(pts), "duration": timeline["end"]}


def plan_segments(timeline, start, duration, seconds, warmup, frame_cap=0, *, segment_cap=None):
    points = timeline["pts"]
    end = min(timeline["end"], start + duration) if duration else timeline["end"]
    first = bisect.bisect_left(points, start - 0.0000005)
    stop = bisect.bisect_left(points, end - 0.0000005)
    if frame_cap:
        stop = min(stop, first + frame_cap)
        end = points[stop] if stop < len(points) else timeline["end"]
    if first >= stop:
        raise ValueError("所选范围内没有完整视频帧。")
    result, current = [], first
    while current < stop:
        boundary = points[current] + seconds
        following = min(stop, max(current + 1, bisect.bisect_left(points, boundary - 0.0000005)))
        if segment_cap:
            following = min(following, current + segment_cap)
        finish = points[following] if following < stop else end
        result.append({"index": len(result), "first": current, "stop": following,
                       "warm_first": max(0, current - warmup), "source_start": points[current],
                       "source_end": finish, "start": points[current] - points[first],
                       "end": finish - points[first], "frames": following - current})
        current = following
    return result


def pts_expression(times):
    """A balanced lookup tree avoids expression depth proportional to frame count."""
    values = [str(round(value * 1000000)) for value in times]
    def branch(lo, hi):
        if hi - lo == 1:
            return values[lo]
        mid = (lo + hi) // 2
        return f"if(lt(N,{mid}),{branch(lo,mid)},{branch(mid,hi)})"
    return branch(0, len(values))


def engine_command(args, src, dimensions, pixel_format, transfer):
    command = ([sys.executable, args.exe] if str(args.exe).lower().endswith(".py") else [args.exe])
    command += ["--nr-video", "--nr-in", f"{src['w']}x{src['h']}",
                "--nr-pixel-format", pixel_format, "--nr-transfer", transfer,
                "--nr-fps", str(src["fps"]),"--nr-primaries",working_primaries(src)]
    for name in ("style", "preset", "intensity", "local_structure", "local_tone", "skin", "global_tone",
                 "detail", "color", "ui_correction", "motion", "motion_engine", "sr_preset",
                 "stability", "protect_skin", "protect_highlights", "render_scale"):
        command += ["--nr-" + name.replace("_", "-"), str(getattr(args, "nr_" + name))]
    for flag in ("edge_aware", "protect_subtitles"):
        if getattr(args, "nr_" + flag, 0):
            command += ["--nr-" + flag.replace("_", "-"), "1"]
    if args.nr_protect:
        command += ["--nr-protect", args.nr_protect]
    if args.nr_auto_mask:
        command += ["--nr-auto-mask"]
    if args.nr_motion_vis:
        command += ["--nr-motion-vis"]
    if dimensions != (src["w"], src["h"]):
        command += ["--nr-width", str(dimensions[0]), "--nr-height", str(dimensions[1])]
    if args.dll_dir:
        command += ["--dll-dir", args.dll_dir]
    if args.adapter >= 0:
        command += ["--adapter", str(args.adapter)]
    return command


class InterpolationPaused(Exception):
    pass


class LayerPaused(Exception):
    pass


class DiskSpacePaused(OSError):
    pass


def require_space(path, required, stage):
    free = shutil.disk_usage(path).free
    if free < required:
        gib = 1024**3
        raise DiskSpacePaused(f"{stage}需要约 {required/gib:.2f} GiB 可用空间，当前仅有 {free/gib:.2f} GiB；释放空间后可继续。")


def check_interpolation(work, pause_file):
    if pause_file and Path(pause_file).exists():
        raise InterpolationPaused
    require_space(work, MIN_INTERPOLATION_FREE_BYTES, "补帧")


def frame_pipe(owners):
    """Give Windows raw-frame transfers a larger kernel buffer than Popen's default."""
    if os.name != "nt":
        return None, subprocess.PIPE
    import _winapi
    import msvcrt
    try:
        read_handle, write_handle = _winapi.CreatePipe(None, 4 * 1024**2)
    except OSError:
        return None, subprocess.PIPE
    pending = [write_handle, read_handle]
    streams = []
    try:
        for access in (os.O_RDONLY, os.O_WRONLY):
            descriptor = msvcrt.open_osfhandle(pending[-1], access | os.O_BINARY | os.O_NOINHERIT)
            pending.pop()
            owners.callback(os.close, descriptor)
            streams.append(descriptor)
    finally:
        for unused in pending:
            _winapi.CloseHandle(unused)
    return tuple(streams)


def stop_prepared_processes(processes):
    for process in processes:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stderr.close()


def discard_prepared_segment(args):
    pending = vars(args).pop("_prepared_segment", None)
    if pending:
        _, processes, pipes, _ = pending
        pipes.close()
        stop_prepared_processes(processes)


def prepare_next_segment(args, decode, command):
    """Overlap seek, decode and fresh model history with checkpoint validation.

    No encoder or output file is opened here. A bounded pipe stalls the
    producer until validation succeeds and the exact same pair is adopted.
    """
    # Custom engines may perform work on launch, even before reading a frame.
    if (os.name != "nt" or Path(command[0]).name.lower() != "video2dlssnr.exe"
            or Path(decode[0]).name.lower() != "ffmpeg.exe"
            or getattr(args, "_prepared_segment", None)):
        return
    processes = []
    try:
        with ExitStack() as pipes:
            source, feed = frame_pipe(pipes)
            drain, sink = frame_pipe(pipes)
            if source is None or drain is None:
                return
            processes.append(subprocess.Popen(decode, stdin=subprocess.DEVNULL, stdout=feed,
                                              stderr=subprocess.PIPE, creationflags=CREATE_FLAGS))
            processes.append(subprocess.Popen(command, stdin=source, stdout=sink,
                                              stderr=subprocess.PIPE, creationflags=CREATE_FLAGS))
            args._prepared_segment = ((decode, command), processes, pipes.pop_all(), drain)
    except OSError:
        # The decoder may already be waiting on its pipe. Retry on demand.
        stop_prepared_processes(processes)


def monitor_pipeline(commands, total, offset, warm, overall, args, interpolation_work=None, *,
                     names=None, input_stream=None, output_stream=None, layer=0, layers=1, next_input=None):
    """Drain every error pipe; terminate all peers after failure or a real stall."""
    processes, threads, logs, metrics = [], [], [], []
    process_started, process_finished = {}, {}
    last_activity = [time.monotonic()]
    unavailable = threading.Event()
    flow_failed = threading.Event()
    visible = [offset]
    lock = threading.Lock()
    started = time.monotonic()
    names = names or ["decode", "engine"] + (["vsr"] if len(commands) == 4 else []) + ["checkpoint_encode"]
    message = "正在增强视频" + (f" · 第 {layer+1}/{layers} 层" if layers > 1 else "")
    if getattr(args, "_stack_mode", None) == "resident":
        message = f"正在增强视频 · {len(args.nr_layers)} 层常驻"
    if getattr(args, "_stream", None):
        action = "增强并追加 MP4" if args._stream.get("append") else "边增强边编码"
        message = message.replace("正在增强视频", action)
    if layers > 1:
        visible[0] = offset + total * layer // layers
        emit("NRJOB", {"frame": visible[0], "total_frames": overall, "phase": "render",
                       "progress": round(94 * visible[0] / overall), "message": message})
    def check_report(failed):
        if flow_failed.is_set():
            raise LayerPaused("NVIDIA 光流计算中断。已保留完成片段，请检查显卡负载和驱动后继续，当前片段会重新处理。")
        if failed:
            if unavailable.is_set():
                raise RuntimeError("NRSTACK_UNAVAILABLE")
            raise RuntimeError("视频处理阶段失败：\n" + "\n".join(logs)[-5000:])

    def drain(pipe, engine=False, vfx=False):
        for raw in iter(pipe.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            with lock:
                last_activity[0] = time.monotonic()
                logs.append(line)
                del logs[:-60]
            if engine and "NRSTACK_UNAVAILABLE" in line:
                unavailable.set()
            if engine and "NVOFA execute failed" in line:
                flow_failed.set()
            progress = re.match(r"NRPROG (\d+) ([\d.]+)", line) if engine else None
            if progress:
                count = min(total, max(0, int(progress.group(1)) - warm))
                visible[0] = offset + (total * layer + count) // layers
                # Use this run's visible work, including previous segment costs.
                # Warmup, new layers and checkpoint hits must not reset or inflate ETA.
                reused, origin = getattr(args, "_progress_origin", None) or (offset, started)
                elapsed = time.monotonic() - origin
                fps = (offset - reused + (total * layer + count) / layers) / elapsed if elapsed > 0 else 0
                emit("NRJOB", {"frame": visible[0], "total_frames": overall,
                     "progress": min(94, round(94 * visible[0] / overall)), "fps": round(fps, 2),
                     "eta": nv.fmt_eta((overall-visible[0])/fps) if fps else "--:--",
                     "phase": "render", "message": message})
            elif interpolation_work and (count := re.fullmatch(r"VFXPROG (\d+)", line)):
                frame = offset + min(total, int(count[1]))
                emit("NRJOB", {"frame": frame, "total_frames": overall, "progress": 94,
                     "phase": "interpolation", "message": f"正在补帧 ×2 · {frame}/{overall} 源帧"})
            elif engine and line.startswith("NRMETRIC "):
                try:
                    metrics.append(json.loads(line[len("NRMETRIC "):]))
                except (ValueError, TypeError):
                    pass
            elif line and (engine or vfx):
                print(line, file=sys.stderr, flush=True)
        pipe.close()
    try:
        # Close every parent-side pipe endpoint before supervising, including on
        # a partial launch. Otherwise a stopped consumer can leave its peer blocked.
        with ExitStack() as pipes:
            source = input_stream
            pending = getattr(args, "_prepared_segment", None)
            if pending:
                if (list(names[:2]) != ["decode", "engine"] or tuple(commands[:2]) != pending[0]
                        or input_stream is not None or any(p.poll() not in (None, 0) for p in pending[1])):
                    discard_prepared_segment(args)
                else:
                    _, pair, endpoints, source = pending
                    pipes.enter_context(endpoints)
                    processes.extend(pair)
                    process_started.update(decode=started, engine=started)
                    del args._prepared_segment
            for index in range(len(processes), len(commands)):
                name, command = names[index], commands[index]
                if index == len(commands) - 1:
                    reader, sink = None, output_stream if output_stream is not None else subprocess.DEVNULL
                else:
                    reader, sink = frame_pipe(pipes)
                process = subprocess.Popen(command, stdin=source, stderr=subprocess.PIPE,
                                           creationflags=CREATE_FLAGS, stdout=sink)
                processes.append(process)
                process_started[name] = time.monotonic()
                source = pipes.enter_context(process.stdout) if sink == subprocess.PIPE else reader
        for name, process in zip(names, processes):
            thread = threading.Thread(target=drain, args=(process.stderr, name == "engine", name == "vsr"), daemon=True)
            thread.start()
            threads.append(thread)
        next_interpolation_check = started
        prepared_early = False
        while any(process.poll() is None for process in processes):
            if interpolation_work and time.monotonic() >= next_interpolation_check:
                check_interpolation(interpolation_work, args.pause_file)
                next_interpolation_check = time.monotonic() + .5
            for name,process in zip(names,processes):
                if process.poll() is not None and name not in process_finished:
                    process_finished[name] = time.monotonic()
            failure = next((process.returncode for process in processes if process.poll() not in (None, 0)), None)
            if failure is not None:
                # An engine may exit before its final cache-mismatch line has
                # reached the reader. Let that thread drain before retry logic.
                for process, thread in zip(processes, threads):
                    if process.poll() not in (None, 0):
                        thread.join(timeout=1)
                check_report(True)
            if time.monotonic() - last_activity[0] > args.stall_timeout:
                raise RuntimeError("视频处理长时间没有进展，已停止本段；已完成片段可继续使用。")
            # The native engine reports only after its writer has flushed
            # and joined. Use teardown time to start the next bounded pipe.
            # The encoder still waits for a validated, committed predecessor.
            if next_input and metrics:
                expected, decoder, tool = next_input
                report = metrics[-1]
                if (report.get("frames") == expected and (report.get("stack_mode") == "resident"
                        or report.get("nr_evaluated_frames") == expected)
                        and not (args.pause_file and Path(args.pause_file).exists())):
                    prepare_next_segment(args, decoder, tool)
                    prepared_early = bool(getattr(args, "_prepared_segment", None))
                next_input = None
            # Let the last live process wake the supervisor immediately. On
            # Windows this is a timed handle wait, not a polling sleep.
            waiting = next((p for p in reversed(processes) if p.returncode is None), None)
            if waiting is not None:
                try:
                    waiting.wait(timeout=.05)
                except subprocess.TimeoutExpired:
                    pass
        for thread in threads:
            thread.join(timeout=5)
        codes = [process.wait() for process in processes]
        check_report(any(codes))
        end=time.monotonic()
        return {"wall_ms": (end - started) * 1000, "engine": metrics[-1] if metrics else {},
                "prepared_input": bool(pending and processes[:2] == pending[1]),
                "prepared_during_teardown": prepared_early,
                "process_wall_ms": {name:(process_finished.get(name,end)-stamp)*1000 for name,stamp in process_started.items()},
                "process_wall_note":"Overlapping lifetimes exclude speculative work before adoption."}
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
        for process in processes:
            process.wait()
        for thread in threads:
            thread.join(timeout=2)


def prediction_frames(segment):
    return max(0, segment.get("stored_frames", segment["frames"]) - segment["frames"])


# FFV1 encodes high-precision RGBA in planar form. Match that layout before
# swscale so downsizing makes the same samples as the former post-decode resize.
def compact_filters(raw_pixel, dimensions):
    width, height = dimensions
    layout = "gbrap16le" if raw_pixel == "rgba64le" else "bgra"
    return f"format={layout},scale={width}:{height}:flags={nv.SWS},format={raw_pixel}"


def validate_segment(ffprobe, path, frames, dimensions, raw_pixel):
    record = probe_checkpoint(ffprobe, path)
    if int(record.get("nb_read_frames", 0)) != frames or (record["width"], record["height"]) != dimensions:
        raise RuntimeError("片段帧数或尺寸校验未通过，未提交完成点。")
    if raw_pixel == "rgba64le" and not high_precision(record):
        raise RuntimeError("高精度片段意外降为 8-bit，未提交完成点。")
    return record["pix_fmt"]


def prediction_path(work, previous, verified):
    previous_raw = (work / previous.get("raw_path", previous["path"])).resolve()
    if (previous_raw.parent != work or not previous_raw.is_file()
            or verified(previous_raw) != previous.get("raw_sha256", previous["sha256"])):
        raise RuntimeError("上一片段的接缝上下文已损坏，请重新处理该片段。")
    return previous_raw


def seam_graph(segment, previous, timeline, raw_pixel, compact, fade, current):
    """Blend two predictions of the SAME source frames, never adjacent times.

    A previous segment keeps a short forward prediction. At a join its first
    prediction continues the old NR history, then fades to the new NR history.
    This removes a hard reset jump without pretending to serialize NGX state.
    """
    # Older checkpoints store the prediction after the visible frames in one file.
    raw_start = previous.get("raw_start", previous["frames"])
    has_rest=segment["frames"]>fade
    graph=(f"[1:v:0]trim=start_frame={raw_start}:end_frame={raw_start+fade},setpts=PTS-STARTPTS,format=gbrap16le[old];")
    if has_rest:
        graph += f"{current}split=2[headsrc][restsrc];"
        graph += f"[headsrc]trim=end_frame={fade},setpts=PTS-STARTPTS,format=gbrap16le[new];"
    else:
        graph += f"{current}trim=end_frame={fade},setpts=PTS-STARTPTS,format=gbrap16le[new];"
    # First frame keeps continuous old-history prediction; last frame is
    # entirely the new prediction. Identical predictions remain identical.
    # blend's N is one-based in the bundled FFmpeg; clamp both endpoints.
    weight=f"clip((N-1)/{max(1,fade-1)},0,1)"
    graph += f"[old][new]blend=all_expr='A*(1-({weight}))+B*({weight})':shortest=1:repeatlast=0[head];"
    packed = "rgba64le" if raw_pixel == "rgba64le" else "bgra"
    if has_rest:
        # Pack only the blended head for 16-bit input. For 8-bit input the
        # historical planar round trip can affect alpha, so keep it intact.
        join_format = "rgba64le" if raw_pixel == "rgba64le" else "gbrap16le"
        graph += (f"[head]format={join_format}[blended];"
                  f"[restsrc]trim=start_frame={fade}:end_frame={segment['frames']},setpts=PTS-STARTPTS,format={join_format}[rest];"
                  "[blended][rest]concat=n=2:v=1:a=0[joined];")
        label="joined"
    else:
        label="head"
    local_times=[t-segment["source_start"] for t in timeline["pts"][segment["first"]:segment["stop"]]]
    graph += f"[{label}]settb=1/1000000,setpts='{pts_expression(local_times)}',format={packed}"
    if compact:
        graph += "," + compact_filters(raw_pixel, compact)
    return graph + "[resolved]"


def resolve_seam(segment, previous, timeline, work, ffmpeg, raw_pixel, src, verified=digest, *, compact=None, ffprobe=None):
    """Resolve a pre-existing raw segment; new renders blend before FFV1 encoding."""
    started=time.monotonic()
    fade = min(segment["frames"], prediction_frames(previous)) if previous else 0
    if not fade:
        return {**segment, "seam_frames": 0, "seam_wall_ms": 0.0, "seam_source_sha256": None}
    raw=work/segment["path"]
    target=work/f"resolved-{segment['index']:06d}.nut"
    partial=target.with_suffix(".partial.nut")
    command=[ffmpeg,"-y","-v","error","-i",str(raw),"-i",str(prediction_path(work, previous, verified))]
    graph = seam_graph(segment, previous, timeline, raw_pixel, compact, fade, "[0:v:0]")
    script=work/f"resolved-{segment['index']:06d}.filter"
    script.write_text(graph,encoding="utf-8")
    command += ["-/filter_complex",str(script),"-map","[resolved]","-fps_mode","passthrough","-enc_time_base","1/1000000",
                "-c:v","ffv1","-level","3","-coder","1","-context","1","-g","1","-slicecrc","1","-f","nut",str(partial)]
    try:
        partial.unlink(missing_ok=True)
        checked(command)
        if compact:
            segment = {**segment, "pixel_format": validate_segment(ffprobe, partial, segment["frames"], compact, raw_pixel)}
        partial.replace(target)
    finally:
        discard_video_partial(partial)
    return {**segment,"path":target.name,"sha256":digest(target),"bytes":target.stat().st_size,
            "seam_frames":fade,"seam_wall_ms":(time.monotonic()-started)*1000,
            "seam_source_sha256":previous.get("raw_sha256",previous.get("sha256"))}


def discard_video_partial(path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def vfx_command(args, effect, raw_pixel, dimensions, target=(), source_fps=None):
    if effect == "fruc":
        return [str(nvidia_video.FRUC), *map(str, dimensions), args._gpu_luid, str(source_fps)]
    return [sys.executable, str(Path(nvidia_video.__file__)), effect, *map(str, dimensions), raw_pixel,
            args._gpu_luid, *map(str, target)]


def require_render_space(work, segment, previous, raw_pixel, dimensions, compact=None, *, layers=(), size=None, streaming=False):
    stored = segment["render_stop"] - segment["first"]
    visible = segment["frames"]
    # The outgoing prediction is native. The incoming blend no longer needs a
    # second complete, unblended segment on disk.
    native_pixels = dimensions[0] * dimensions[1] * (stored - visible)
    width, height = compact or dimensions
    raw_bytes = (native_pixels + width * height * visible) * (8 if raw_pixel == "rgba64le" else 4)
    if streaming:
        # Only the short overlap is written losslessly. Allow ample encoded
        # headroom per visible pixel without reserving a full raw segment.
        raw_bytes = native_pixels * 8 + width * height * visible
    reserve = max(512 * 1024**2, min(shutil.disk_usage(work).total // 10, 2 * 1024**3))
    if len(layers) > 1:
        count = segment["render_stop"] - segment["warm_first"]
        scratch = size[0] * size[1] * count * 8
        # Final encoding reads one raw file, earlier transitions need at most two.
        raw_bytes = max(scratch + raw_bytes, min(2, len(layers)-1) * scratch)
        caches = (stack_cache_bytes(size, row["render_scale"], count) for row in layers)
        if not streaming:
            raw_bytes += min(STACK_CACHE_BUDGET, sum(n for n in caches if n <= STACK_CACHE_BUDGET))
    require_space(work, raw_bytes + reserve, "写入下一段增强视频")


def warn_remaining_space(work, sample, remaining):
    if remaining <= 0:
        return
    files = {sample["path"], sample.get("raw_path", sample["path"])}
    try:
        per_segment = sample.get("video_bytes") or sum((work / name).stat().st_size for name in files)
        estimate = per_segment * remaining / sample["frames"]
        free = shutil.disk_usage(work).free
    except OSError:
        return
    if estimate > free:
        emit("NRINFO", {"phase": "disk_estimate", "message":
             f"按首段粗估，剩余增强中间文件约需 {estimate/1024**3:.1f} GiB，当前可用 {free/1024**3:.1f} GiB。"})


# Match NrVideoCache::Budget, but share it across the entire stack, including
# already committed segments. Native frame payloads are RGBA half + two SHA-256s.
STACK_CACHE_BUDGET = 1024**3
LAYER_POST = {"detail", "color", "stability", "protect_skin", "protect_highlights", "edge_aware"}


def stack_cache_bytes(dimensions, scale, count):
    width, height = (math.ceil(value * scale) for value in dimensions)
    return 64 + count * (width * height * 8 + 64)


def choose_stack_mode(rows, native, size, counts, *, protect_subtitles=False, mode="auto"):
    """Choose once for the entire job, including all temporal padding."""
    if (len(rows) < 2 or mode == "serial" or size != native or protect_subtitles
            or any(row["detail"] == 0 for row in rows)):
        return "serial"
    if mode == "resident":
        return "resident"
    total = 0
    for count in counts:
        total += sum(stack_cache_bytes(size, row["render_scale"], count) for row in rows)
        if total > STACK_CACHE_BUDGET:
            return "resident"
    return "serial"


# Bound serial scratch even on large clips. Keep at least one second of
# visible frames per full segment to avoid pathological restart frequency.
SERIAL_RAW_TARGET = 4 * 1024**3


def serial_segment_cap(size, fps, warmup, overlap):
    """Visible frames fitting the per-file target after temporal padding."""
    frames = SERIAL_RAW_TARGET // (size[0] * size[1] * 8)
    return max(1, math.ceil(fps), frames - warmup - overlap)


def serial_plan(args, timeline, plan, size, fps, overlap, checkpoint):
    # Explicit serial mode honors the requested segment duration. A previous
    # run keeps its own boundaries even if a newer worker uses a different cap.
    if (getattr(args, "nr_stack_mode", "auto") != "auto"
            or (checkpoint.get("segments") and not checkpoint.get("stack_segment_limit"))):
        return plan
    limit = checkpoint.get("stack_segment_limit") or serial_segment_cap(size, fps, args.warmup_frames, overlap)
    if all(part["frames"] <= limit for part in plan):
        return plan
    checkpoint["stack_segment_limit"] = limit
    parts = plan_segments(timeline, args.start, args.duration, args.segment_seconds, args.warmup_frames,
                          args.frames, segment_cap=limit)
    for part in parts:
        part["render_stop"] = min(parts[-1]["stop"], part["stop"] + overlap)
    emit("NRINFO", {"message": f"为减少层间临时空间，每段最多处理 {limit} 个可见帧。"})
    return parts


def resident_args(rows):
    args = []
    for row in rows:
        values = (row["preset"], row["style"], row["intensity"], row["local_structure"],
                  row["local_tone"], row["global_tone"], row["skin"], row["detail"], row["color"],
                  row["render_scale"], row["protect_skin"], row["protect_highlights"],
                  int(row["edge_aware"]), row["stability"])
        args.extend(["--nr-video-layer", ",".join(map(str, values))])
    return args


def resident_metrics(metrics, rows, count):
    engine = metrics["engine"]
    layers = engine.get("nr_layers", [])
    if (engine.get("stack_mode") != "resident" or engine.get("frames") != count
            or not isinstance(layers, list) or len(layers) != len(rows)):
        raise RuntimeError("常驻引擎未确认完整的视频串联层或帧数。")
    for index, (layer, row) in enumerate(zip(layers, rows)):
        if not isinstance(layer, dict) or layer.get("layer") != index + 1 or layer.get("preset") != row["preset"]:
            raise RuntimeError(f"常驻引擎第 {index+1} 层的顺序或模型与请求不符。")
        verify_layer(layer, index, count, None, 0)
        layer["render_scale"] = row["render_scale"]
    if engine.get("nr_evaluated_frames") != count * len(rows) or any(
            layer.get("nr_evaluated_frames") != count for layer in layers):
        raise RuntimeError("常驻引擎未完成所有层的模型推理。")
    return dict(metrics, layers=layers, stack_mode="resident", stack_temp_bytes=0)


def layer_cache(args, work, segment, index, size, count):
    """Keep a completed model stage only when the shared stack budget permits."""
    if getattr(args, "_stream", None):
        return None, 0, []
    rows = getattr(args, "nr_layers", [])
    identity = {"model": args._nr_model_key, "source_start": segment["warm_first"]}
    folder = f"segment-{segment['index']:06d}"
    if rows:
        folder += f"-layer-{index + 1:02d}"
        # Upstream composites become part of the current model input.
        current = {k: v for k, v in rows[index].items() if k not in LAYER_POST}
        identity.update(prefix=rows[:index], layer=current)
        if index:
            identity.update(protect=args.nr_protect, subtitles=args.nr_protect_subtitles)
    model = work / "nr" / folder / "model.nrvc"
    before = 0
    if len(rows) > 1:
        before = model.stat().st_size if model.is_file() else 0
        required = stack_cache_bytes(size, rows[index]["render_scale"], count)
        if args._stack_cache_bytes - before + required > STACK_CACHE_BUDGET:
            return None, 0, []
    cache_key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return model, before, ["--nr-cache-dir", str(model.parent), "--nr-cache-frames", str(count),
                           "--nr-cache-key", cache_key]


def verify_layer(engine, index, count, output, expected):
    counters = ("nr_evaluated_frames", "cached_nr_frames", "bypassed_nr_frames")
    if any(type(engine.get(key, 0)) is not int or engine.get(key, 0) < 0 for key in counters):
        raise RuntimeError(f"第 {index+1} 层帧数记录无效。")
    accounted = sum(engine.get(k, 0) for k in counters)
    if engine.get("frames") != count or accounted != count:
        raise RuntimeError(f"第 {index+1} 层帧数校验失败，预期 {count} 帧，实际 {engine.get('frames')} 帧，计入 {accounted} 帧。")
    if output is not None and os.fstat(output.fileno()).st_size != expected:
        raise RuntimeError(f"第 {index+1} 层输出的无损帧长度不正确。")


def process_layers(args, src, dimensions, raw_pixel, transfer, segment, work, decode, encode, overall, parts, timeline):
    """Keep an eligible stack resident or serialize sessions without lossy conversions."""
    rows = getattr(args, "nr_layers", [])
    resident = getattr(args, "_stack_mode", None) == "resident"
    layers = 1 if resident else (len(rows) or 1)
    native = (src["w"], src["h"])
    vsr = getattr(args, "_vsr", False)
    size = native if vsr else dimensions
    count = segment["render_stop"] - segment["warm_first"]
    expected = size[0] * size[1] * count * (8 if raw_pixel == "rgba64le" else 4)
    previous = output = None
    results, timings = [], {}
    started = time.monotonic()
    try:
        for index, row in enumerate(rows[:layers] or [{}]):
            if index and args.pause_file and Path(args.pause_file).exists() and not args.dry_run:
                raise LayerPaused
            settings = copy.copy(args)
            for key, value in row.items():
                setattr(settings, "nr_" + key, value)
            first, last = index == 0, index == layers - 1
            frame = src if first else dict(src, w=size[0], h=size[1])
            tool = engine_command(settings, frame, size, raw_pixel, transfer)
            if resident:
                model = None
                tool += resident_args(rows)
            else:
                model, before, cache_args = layer_cache(args, work, segment, index, size, count)
                tool += cache_args
            stages = [("decode", decode)] if first else []
            stages.append(("engine", tool))
            if last:
                if vsr:
                    stages.append(("vsr", vfx_command(args, "vsr", raw_pixel, native, dimensions)))
                stages.append(("checkpoint_encode", encode))
            if args.dry_run:
                for name, command in stages:
                    label = f"layer-{index+1}" if rows and name == "engine" else name
                    print(label + ": " + subprocess.list2cmdline(command))
                continue
            # TemporaryFile uses delete-on-close on Windows, including job cancellation.
            # At any time only the previous and next layer have raw buffers on disk.
            output = None if last else tempfile.TemporaryFile(dir=work, prefix="nr-layer-")
            names, commands = zip(*stages)
            next_input = None
            if layers == 1 and getattr(args, "_stream", None) and segment["stop"] < overall[-1]["stop"]:
                following = overall[segment["index"] + 1]
                next_input = (count, decode_command(decode[0], args.inp, src, raw_pixel, timeline, following), tool)
            for attempt in range(2):
                if previous is not None:
                    previous.seek(0)
                if output is not None:
                    output.seek(0)
                    output.truncate()
                if last:
                    for path, _ in parts:
                        path.unlink(missing_ok=True)
                try:
                    metrics = monitor_pipeline(commands, segment["frames"], segment["first"] - overall[0]["first"],
                                segment["first"] - segment["warm_first"], overall[-1]["stop"] - overall[0]["first"],
                                args, names=names, input_stream=previous, output_stream=output, layer=index, layers=layers,
                                next_input=next_input)
                    break
                except RuntimeError as exc:
                    if attempt or model is None or "NR cache identity mismatch" not in str(exc):
                        raise
                    # Remove only this generated file. Rewind its input on retry.
                    if model.resolve() != model or model.is_symlink():
                        raise RuntimeError("NR 缓存目录无效，拒绝清理。") from exc
                    model.unlink(missing_ok=True)
                    emit("NRINFO", {"message": "本段 NR 缓存校验不匹配，已丢弃并重新计算。"})
            if (next_input and not metrics.get("prepared_during_teardown")
                    and not (args.pause_file and Path(args.pause_file).exists())):
                prepare_next_segment(args, next_input[1], tool)
            if resident:
                return resident_metrics(metrics, rows, count)
            if not rows:
                return metrics
            if layers > 1 and model is not None:
                args._stack_cache_bytes += (model.stat().st_size if model.is_file() else 0) - before
            engine = metrics["engine"]
            verify_layer(engine, index, count, output, expected)
            if previous is not None:
                previous.close()
            previous, output = output, None
            results.append(dict(engine, layer=index+1, preset=row["preset"], render_scale=row["render_scale"],
                                pipeline_ms=metrics["wall_ms"]))
            for name, ms in metrics["process_wall_ms"].items():
                timings[f"engine_{index+1}" if name == "engine" else name] = ms
        if not args.dry_run:
            return dict(metrics, wall_ms=(time.monotonic() - started) * 1000, layers=results, process_wall_ms=timings,
                        stack_mode="serial", stack_temp_bytes=expected * min(2, layers - 1))
    finally:
        if previous is not None:
            previous.close()
        if output is not None:
            output.close()


def hdr_input_options(ffprobe, path, index, src):
    """Restore static HDR side data on raw input without decoding a second 4K stream."""
    if src["trc"] not in {"smpte2084", "arib-std-b67"}:
        return []
    info = checked([ffprobe, "-v", "error", "-select_streams", str(index),
                    "-read_intervals", "%+#16", "-show_frames", "-of", "json", str(path)])
    frames = json.loads(info.stdout).get("frames", [])
    if not frames:
        raise RuntimeError("无法确认视频的静态 HDR 信息。")
    options = []
    for item in frames[0].get("side_data_list", []):
        if item["side_data_type"] == "Mastering display metadata":
            def scaled(key, units=50000):
                return round(Fraction(item.get(key, "0")) * units)
            spec = "".join(f"{label}({scaled(key + '_x')},{scaled(key + '_y')})"
                           for label, key in (("G", "green"), ("B", "blue"), ("R", "red"), ("WP", "white_point")))
            spec += f"L({scaled('max_luminance', 10000)},{scaled('min_luminance', 10000)})"
            options += ["-mastering_display", spec]
        elif item["side_data_type"] == "Content light level metadata":
            options += ["-content_light", f"{item['max_content']},{item['max_average']}"]
    return options


def stream_supported(codec, container, timing, interpolation, transfer):
    return (timing == "preserve" and not interpolation
            and codec in {"hevc_nvenc", "av1_nvenc", "h264_nvenc"}
            and not (codec == "h264_nvenc" and transfer in {"smpte2084", "arib-std-b67"})
            and container in {"mp4", "mov", "mkv"})


def prefer_stream(mode, segment_count, dimensions, frames):
    return mode in ("stream", "append") or (mode == "auto" and segment_count >= 2
                                and math.prod(dimensions) * frames * 8 >= 1024**3)


def stream_profile(args, src, plan, dimensions, desired, ffprobe):
    """Only split encodes that can be joined without scaling or resampling at mux time."""
    mode = getattr(args, "checkpoint_mode", "auto")
    if not prefer_stream(mode, len(plan), dimensions, plan[-1]["stop"] - plan[0]["first"]):
        return None
    codec = nv.resolve_codec(args.codec)
    hdr = src["trc"] in {"smpte2084", "arib-std-b67"}
    if not stream_supported(codec, Path(args.out).suffix.lower()[1:], args.timing,
                            getattr(args, "frame_interpolation", False), src["trc"]):
        if mode in ("stream", "append"):
            raise ValueError("边处理边编码需要 NVENC、保留原时间戳、关闭补帧，并选择 MP4、MOV 或 MKV。HDR 请选择 HEVC 或 AV1。")
        return None
    encoded = copy.copy(args)
    if hdr:
        encoded.bit_depth = 10
    tags = nv.colour_tags(src)
    flags, pixel = nv.video_args(codec, encoded, *desired, tags)
    return {"version": 1, "codec": codec, "flags": flags, "pixel": pixel,
            "hdr_options": hdr_input_options(ffprobe, args.inp, src["video_index"], src), "dimensions": list(desired)}


def delivery_filters(src, tags, dimensions, desired, pixel):
    filters = []
    if tuple(dimensions) != tuple(desired):
        filters.append(f"scale={desired[0]}:{desired[1]}:flags={nv.SWS}")
    rgb = pixel in {"bgr0", "bgra", "rgba64le", "rgb48le", "gbrp16le"}
    if not rgb:
        filters.append(f"scale=out_color_matrix={tags[0]}:out_range=tv:flags={nv.SWS}")
    if src.get("sample_aspect_ratio", "1:1") != "1:1":
        filters.append("setdar=dar=" + src["display_aspect_ratio"].replace(":", "/") + ":max=65535")
    filters += [f"format={pixel}", f"setparams=colorspace={'gbr' if rgb else tags[0]}:color_primaries={tags[1]}:color_trc={tags[2]}:range={'pc' if rgb else 'tv'}"]
    return filters


def hardware_segment_matches(ffmpeg, path, times):
    """Decode the complete segment. A partial or ambiguous scan requires software validation."""
    try:
        result = checked(hardware_pts_command(ffmpeg, path, "0:v:0"), timeout=90)
        rows = result.stdout.splitlines()
        if result.stderr or not rows or len(rows) != len(times):
            return False
        base = rows[0].split()[-1]
        step = float(Fraction(base.decode("ascii")))
        if step <= 0:
            return False
        for row, expected in zip(rows, times):
            ticks, unit = row.split()
            if unit != base or abs(int(ticks) * step - expected) > .000003:
                return False
        return True
    except (RuntimeError, OSError, ValueError, ArithmeticError, IndexError, subprocess.TimeoutExpired):
        return False


def validate_stream(ffprobe, path, profile, src, times, *, segment, ffmpeg=None, metrics=None):
    """Check packet cadence, closed segment start, decoded dimensions and video signalling."""
    fields = "stream=width,height,codec_name,pix_fmt,color_transfer,color_primaries,color_space,nb_read_frames"
    # Keep CPU cores free for the next engine. The independent packet, stream,
    # keyframe and HDR checks below apply to both decoders.
    width, height = profile["dimensions"]
    hardware = (segment and ffmpeg and profile["codec"] in {"hevc_nvenc", "h264_nvenc"}
                and width * height >= 1920 * 1080 and len(times) >= 240
                and hardware_segment_matches(ffmpeg, path, times))
    count = segment and not hardware
    if metrics is not None:
        metrics["validation_decoder"] = "nvdec" if hardware else "ffprobe"
    probe = checked([ffprobe, "-v", "error", "-threads", str(min(12, os.cpu_count() or 1)),
                     "-select_streams", "v:0", *(["-count_frames"] if count else []), "-show_entries", fields, "-of", "json", str(path)])
    stream = json.loads(probe.stdout)["streams"][0]
    if (probe.stderr or [stream["width"], stream["height"]] != profile["dimensions"]
            or stream.get("codec_name") != profile["codec"].split("_")[0]
            or count and int(stream.get("nb_read_frames", 0)) != len(times)):
        raise RuntimeError("编码片段的解码、尺寸或帧数校验失败。")
    if profile["pixel"] == "p010le" and "10" not in stream.get("pix_fmt", ""):
        raise RuntimeError("编码片段意外降为 8 位。")
    if src["trc"] in {"smpte2084", "arib-std-b67"}:
        tags = tuple(stream.get(k) for k in ("color_space", "color_primaries", "color_transfer"))
        if tags != nv.colour_tags(src):
            raise RuntimeError(f"HDR 色彩标记校验未通过，实际为 {tags}。")
        if profile["hdr_options"] and hdr_input_options(ffprobe, path, "v:0", src) != profile["hdr_options"]:
            raise RuntimeError("编码视频的 HDR 静态母版或亮度信息发生变化，未提交本段。")
    packets = checked([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                       "packet=pts_time,flags", "-of", "csv=p=0", str(path)])
    rows = packets.stdout.splitlines()
    if packets.stderr or not rows or b"K" not in rows[0]:
        raise RuntimeError("编码片段未以可独立解码的关键帧开始。")
    points = sorted(float(line.split(b",", 1)[0]) for line in rows if line and line[:1] in b"-0123456789")
    tolerance = .00101 if path.suffix.lower() == ".mkv" else .000003
    if len(points) != len(times) or any(abs(a - b) > tolerance for a, b in zip(points, times)):
        raise RuntimeError("编码视频时间轴或帧数与源选区不一致，请改用无损断点。")
    return stream["pix_fmt"]


def prediction_tail(script, graph, frames):
    # Both graphs read the same decoded frames by reference. A late tail
    # sink in the blend graph can buffer a whole segment (30 GiB at 4K).
    # Keep both inputs directly connected to the decoder for HDR side data.
    tail = script.with_suffix(".tail.filter")
    tail.write_text(graph + f",trim=start_frame={frames},setpts=PTS-STARTPTS[native]", encoding="utf-8")
    return ["-/filter_complex", str(tail)]


def stream_outputs(encode, profile, script, src, dimensions, segment, previous, timeline, raw_pixel,
                   filters, fade, work, verified, partial, tail_partial, ffv1):
    feed = []
    # Both inputs carry static metadata because blend inherits its first input.
    graph = "[0:v]" + ",".join(filters)
    if fade:
        encode += [*profile["hdr_options"], "-i", str(prediction_path(work, previous, verified))]
        if tail_partial:
            feed = prediction_tail(script, graph, segment["frames"])
            graph += f",trim=end_frame={segment['frames']}"
        graph += "[visible];"
        graph += seam_graph(segment, previous, timeline, raw_pixel, None, fade, "[visible]")
        graph += ";[resolved]"
    elif tail_partial:
        graph += (",split[picture][tail];"
                  f"[tail]trim=start_frame={segment['frames']},setpts=PTS-STARTPTS[native];"
                  f"[picture]trim=end_frame={segment['frames']},")
    else:
        graph += ","
    graph += ",".join(delivery_filters(src, nv.colour_tags(src), dimensions, profile["dimensions"], profile["pixel"]))
    script.write_text(graph + "[delivery]", encoding="utf-8")
    flags = list(profile["flags"])
    # NVENC may zero mastering/CLL metadata when the whole clip fits in lookahead.
    if segment["frames"] < 40 and "-rc-lookahead" in flags:
        flags[flags.index("-rc-lookahead") + 1] = "0"
    encode += ["-/filter_complex", str(script), *feed, "-map", "[delivery]", "-fps_mode", "passthrough",
               "-enc_time_base", "1/1000000", "-video_track_timescale", "1000000",
               *flags, "-map_metadata", "-1", "-map_chapters", "-1", "-f", "mp4", str(partial)]
    if tail_partial:
        encode += ["-map", "[native]", *ffv1, "-f", "nut", str(tail_partial)]


def decode_command(ffmpeg, path, src, raw_pixel, timeline, segment):
    source_start = timeline["pts"][segment["warm_first"]]
    count = segment["render_stop"] - segment["warm_first"]
    tags = nv.colour_tags(src)
    setp = f"setparams=colorspace={tags[0]}:color_primaries={tags[1]}:color_trc={tags[2]}"
    return [ffmpeg, "-v", "error", "-ss", f"{max(0,source_start-.000001):.6f}", "-i", path,
            "-map", f"0:v:{src.get('video_ordinal',0)}", "-an", "-sn", "-dn", "-frames:v", str(count),
            "-vf", f"{setp},scale=flags={nv.SWS},format={raw_pixel}",
            "-fps_mode", "passthrough", "-f", "rawvideo", "-"]


def render_segment(args, src, timeline, segment, work, ffmpeg, ffprobe, raw_pixel, transfer, dimensions, overall, previous=None, *, verified=digest, compact=None):
    warm = segment["first"] - segment["warm_first"]
    stored_frames = segment["render_stop"] - segment["first"]
    lookahead = stored_frames - segment["frames"]
    fade = min(segment["frames"], prediction_frames(previous)) if previous else 0
    tags = nv.colour_tags(src)
    work_primary = working_primaries(src)
    decode = decode_command(ffmpeg, args.inp, src, raw_pixel, timeline, segment)
    target = work / f"segment-{segment['index']:06d}.nut"
    if lookahead:
        prefix = target.with_suffix("")
        partial = prefix.with_name(prefix.name + "-0.partial.nut")
        tail_partial = prefix.with_name(prefix.name + "-1.partial.nut")
        # FFV1 uses one independently decodable packet per frame (-g 1).
        mux = ["-f", "segment", "-segment_format", "nut", "-segment_frames", str(segment["frames"]),
               "-reset_timestamps", "1", str(prefix).replace("%", "%%") + "-%d.partial.nut"]
    else:
        partial, tail_partial = target.with_suffix(".partial.nut"), None
        mux = ["-f", "nut", str(partial)]
    local_times = [t-segment["source_start"] for t in timeline["pts"][segment["first"]:segment["render_stop"]]]
    filters = [f"trim=start_frame={warm}", "settb=1/1000000", f"setpts='{pts_expression(local_times)}'",
               f"format={raw_pixel if raw_pixel=='rgba64le' else 'bgra'}",
               f"setparams=colorspace=gbr:color_primaries={work_primary if transfer!='sdr' else tags[1]}:color_trc={tags[2]}:range=pc"]
    script = work / f"segment-{segment['index']:06d}.filter"
    # At the first segment there is no incoming seam. Write its visible frames
    # at delivery size and keep only the short outgoing prediction at native size.
    stream = getattr(args, "_stream", None)
    hdr_options = stream["hdr_options"] if stream else []
    encode = [ffmpeg, "-y", "-v", "error", *hdr_options, "-f", "rawvideo", "-pix_fmt", raw_pixel,
              "-s", f"{dimensions[0]}x{dimensions[1]}", "-framerate", src["rate"], "-i", "-"]
    ffv1 = ["-fps_mode", "passthrough", "-enc_time_base", "1/1000000", "-c:v", "ffv1",
            "-level", "3", "-coder", "1", "-context", "1", "-g", "1", "-slicecrc", "1"]
    visible_size = compact or dimensions
    if stream:
        target = work / f"encoded-{segment['index']:06d}.mp4"
        partial = target.with_suffix(".partial.mp4")
        stream_outputs(encode, stream, script, src, dimensions, segment, previous, timeline, raw_pixel,
                       filters, fade, work, verified, partial, tail_partial, ffv1)
    elif fade:
        feed = []
        # Blend the incoming predictions in the raw encode graph. Keep the
        # outgoing tail native and untouched for the following segment.
        target = work / f"resolved-{segment['index']:06d}.nut"
        partial = target.with_suffix(".partial.nut")
        encode += ["-i", str(prediction_path(work, previous, verified))]
        graph = "[0:v]" + ",".join(filters)
        if tail_partial is not None:
            feed = prediction_tail(script, graph, segment["frames"])
            graph += f",trim=end_frame={segment['frames']}"
        graph += "[visible];"
        graph += seam_graph(segment, previous, timeline, raw_pixel, compact, fade, "[visible]")
        script.write_text(graph, encoding="utf-8")
        encode += ["-/filter_complex", str(script), *feed, "-map", "[resolved]", *ffv1, "-f", "nut", str(partial)]
        if tail_partial is not None:
            encode += ["-map", "[native]", *ffv1, "-f", "nut", str(tail_partial)]
    elif visible_size != dimensions and tail_partial is not None:
        graph = ("[0:v]" + ",".join(filters) + "[prepared];[prepared]split[visible][tail];"
                 f"[visible]trim=end_frame={segment['frames']},{compact_filters(raw_pixel, visible_size)}[small];"
                 f"[tail]trim=start_frame={segment['frames']},setpts=PTS-STARTPTS[native]")
        script.write_text(graph, encoding="utf-8")
        encode += ["-/filter_complex", str(script),
                   "-map", "[small]", *ffv1, "-f", "nut", str(partial),
                   "-map", "[native]", *ffv1, "-f", "nut", str(tail_partial)]
    else:
        if visible_size != dimensions:
            filters.append(compact_filters(raw_pixel, visible_size))
        script.write_text(",".join(filters), encoding="utf-8")
        encode += ["-/filter:v", str(script), *ffv1, *mux]
    parts = [(partial, segment["frames"])]
    if tail_partial is not None:
        parts.append((tail_partial, lookahead))
    try:
        metrics = process_layers(args, src, dimensions, raw_pixel, transfer, segment, work,
                                 decode, encode, overall, parts, timeline)
        if args.dry_run:
            return None
        validation_started = time.monotonic()
        if stream:
            try:
                with ThreadPoolExecutor(max_workers=1) as checks:
                    tail_check = checks.submit(validate_segment, ffprobe, tail_partial, lookahead,
                                               dimensions, raw_pixel) if tail_partial else None
                    fmt = validate_stream(ffprobe, partial, stream, src, local_times[:segment["frames"]],
                                          segment=True, ffmpeg=ffmpeg, metrics=metrics)
            except RuntimeError as exc:
                raise StreamValidationFailed(str(exc)) from exc
            if tail_check:
                tail_check.result()
        else:
            fmt = validate_segment(ffprobe, partial, segment["frames"], visible_size, raw_pixel)
            if tail_partial is not None:
                validate_segment(ffprobe, tail_partial, lookahead, dimensions, raw_pixel)
        metrics["validation_ms"] = (time.monotonic() - validation_started) * 1000
        partial.replace(target)
        resolved = {**segment, "path": target.name, "stored_frames": stored_frames, "completed": True,
                    "metrics": metrics, "pixel_format": fmt, "sha256": digest(target), "bytes": target.stat().st_size,
                    "seam_frames": fade, "seam_wall_ms": 0.0,
                    "seam_source_sha256": previous.get("raw_sha256", previous["sha256"]) if fade else None}
        if stream:
            resolved["checkpoint_mode"] = "stream"
        if fade:
            metrics["seam_in_checkpoint_encode"] = True
        if tail_partial is not None:
            tail = target.with_name(f"tail-{segment['index']:06d}.nut")
            tail_partial.replace(tail)
            resolved.update(raw_path=tail.name, raw_sha256=verified(tail), raw_start=0)
        resolved["metrics"]["seam_wall_ms"]=resolved["seam_wall_ms"]
        return resolved
    finally:
        for path, _ in parts:
            discard_video_partial(path)


def append_first_tracks(args, src, checkpoint, work, ffmpeg, ffprobe, part, times):
    """Use the existing track selection, edit lists and AAC priming exactly once."""
    encoded = work / part["path"]
    if not ((args.audio != "none" and src.get("audio_streams")) or
            (args.preserve_media and (src.get("subtitle_streams") or src.get("chapters")))):
        return encoded
    seed = work / "first-tracks.partial.mp4"
    discard_video_partial(seed)
    start, duration = checkpoint["source_start"], checkpoint["duration"]
    command = [ffmpeg, "-y", "-v", "error", "-i", str(encoded), "-ss", f"{start:.6f}", "-i", args.inp]
    if args.preserve_media:
        chapters = work / "chapters.ffmetadata"
        write_chapters(src, start, duration, chapters)
        command += ["-f", "ffmetadata", "-i", str(chapters)]
    command += ["-map", "0:v:0", *media_args(src, ".mp4", args, start, duration)]
    if args.preserve_media:
        command += ["-map_chapters", "2"]
    command += ["-fps_mode", "passthrough", "-video_track_timescale", "1000000", "-c:v", "copy",
                "-t", f"{duration:.6f}", str(seed)]
    try:
        emit("NRINFO", {"message": "正在写入音轨、字幕和章节，后续只追加视频。"})
        checked(command)
        validate_stream(ffprobe, seed, checkpoint["stream"], src, times[:part["frames"]], segment=False)
        encoded.unlink()
        return seed
    except Exception:
        discard_video_partial(seed)
        raise


def finish_append(writer, args, checkpoint, src, ffprobe, times):
    emit("NRJOB", {"frame": checkpoint["total_frames"], "total_frames": checkpoint["total_frames"],
                   "progress": 98, "phase": "encoding", "message": "正在写入 MP4 索引并校验时间轴…"})
    started = time.monotonic()
    check_encode_pause(args.pause_file)
    checkpoint["metrics"]["index_bytes"] = writer.finish(checkpoint["duration"])
    validate_stream(ffprobe, writer.path, checkpoint["stream"], src, times, segment=False)
    check_encode_pause(args.pause_file)
    return (time.monotonic() - started) * 1000, checkpoint["stream"]["codec"]


def commit_segment(path, checkpoint, completed):
    """Retire the preceding overlap only after its successor is durable."""
    retired = None
    if checkpoint.get("stream") and len(completed) > 1:
        previous = completed[-2]
        name = previous.pop("raw_path", None)
        if name == f"tail-{previous['index']:06d}.nut":
            retired = path.parent / name
    checkpoint["segments"] = completed
    atomic_json(path, checkpoint)
    if retired:
        discard_video_partial(retired)


def restore_stream_tail(args, src, timeline, previous, work, ffmpeg, ffprobe, raw_pixel, transfer,
                        dimensions, plan, verified):
    """Rebuild just the predecessor's overlap if a later encoded segment was damaged.

    Only its unblended lookahead is needed. The verified visible output stays
    untouched and no earlier overlap is required to generate this tail.
    """
    emit("NRINFO", {"message": "分段缺失，正在从原素材恢复前一段的接缝上下文。"})
    part = plan[previous["index"]]
    with tempfile.TemporaryDirectory(prefix="restore-", dir=work) as folder:
        restored = render_segment(args, src, timeline, part, Path(folder), ffmpeg, ffprobe,
                                  raw_pixel, transfer, dimensions, plan, verified=verified)
        name = restored["raw_path"]
        (Path(folder) / name).replace(work / name)
    previous.update(raw_path=name, raw_sha256=restored["raw_sha256"], raw_start=0)
    return restored["metrics"]


PREVIEW_NVDEC = ("-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-threads", "1")
PREVIEW_DOWNLOAD = "hwdownload,format=p010le,format=yuv420p10le"


def prefer_preview_nvdec(info, *, window=False):
    # Seeking two streams benefits from NVDEC. For a whole HEVC preview,
    # software decode already provides the planar 10-bit input zscale needs,
    # avoiding a full P010 download and conversion on every frame.
    return (info.get("trc") in {"smpte2084", "arib-std-b67"}
            and (info.get("video_codec") == "av1" or (window and info.get("video_codec") == "hevc"))
            and info.get("pix_fmt") == "yuv420p10le" and not info.get("rotation")
            and info["w"] * info["h"] >= 1920 * 1080)


def sdr_proxy_filter(src, rgb_input=True, *, bounds=None):
    """Explicit HDR-to-SDR conversion; never attach HDR tags to an 8-bit proxy."""
    if src.get("trc") not in {"smpte2084", "arib-std-b67"}:
        return ""
    primaries = src.get("primaries") if src.get("primaries") != "unknown" else "bt2020"
    matrix = "gbr" if rgb_input else nv.colour_tags(src)[0]
    source_range = "full" if rgb_input or src.get("range") == "pc" else "limited"
    # Only disposable display proxies opt in. Resize during conversion to
    # linear light, before the expensive full-float gamut and tone mapping.
    resize = ""
    if bounds:
        w, h = src["w"], src["h"]
        scale = min(1, bounds[0] / w, bounds[1] / h)
        width, height = (max(2, int(side * scale) // 2 * 2) for side in (w, h))
        if (width, height) != (w, h):
            resize = f":w={width}:h={height}:filter=bicubic"
    return (f"zscale=pin={primaries}:tin={src['trc']}:min={matrix}:rin={source_range}:p={primaries}:m=gbr:t=linear:npl=100{resize},"
            "format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=mobius:desat=0,"
            "zscale=t=bt709:m=bt709:r=limited")


def media_args(src, ext, args, start, duration):
    def copied_audio_tail(stream, index):
        if ext not in {".mp4", ".mov"} or stream.get("codec_name") != "aac":
            return []
        end = duration
        try:
            source_end = float(stream["start_time"]) + float(stream["duration"]) - src["format_start_time"] - start
            if 0 < source_end < duration:
                end = source_end
        except (KeyError, TypeError, ValueError):
            pass
        # Preserve the final AAC packet bytes while keeping its padding outside the playable clip.
        return [f"-bsf:a:{index}", f"setts=duration='min(DURATION,max(0,round({end:.6f}/TB)-PTS))'"]

    streams = src.get("audio_streams", [])
    if not args.preserve_media:
        flags = nv.audio_args(src, ext, args.audio, args.audio_bitrate)
        if streams and flags[-2:] == ["-c:a", "copy"]:
            flags += copied_audio_tail(streams[0], 0)
        # FFmpeg automatically copies chapters, even with explicit stream maps.
        return flags + ["-map_chapters", "-1", "-map_metadata", "-1"]
    result = []
    if args.audio == "none":
        result += ["-an"]
    else:
        for index, stream in enumerate(streams):
            result += ["-map", f"1:a:{index}?"]
            mode = args.audio
            if mode == "auto":
                permitted = nv.COPYABLE_AUDIO[ext]
                mode = "copy" if permitted is None or stream.get("codec_name") in permitted else ("opus" if ext == ".webm" else "aac")
            result += [f"-c:a:{index}", "libopus" if mode == "opus" else "pcm_s24le" if mode == "pcm" else mode]
            if mode == "copy":
                result += copied_audio_tail(stream, index)
            elif mode in {"aac", "opus"}:
                result += [f"-b:a:{index}", f"{args.audio_bitrate}k"]
    text_subtitles = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
    selected = 0
    for index, stream in enumerate(src.get("subtitle_streams", [])):
        codec = stream.get("codec_name")
        if ext != ".mkv" and codec not in text_subtitles:
            emit("NRINFO", {"message": f"目标容器不支持字幕 {codec}，保留原素材中的该字幕。"})
            continue
        result += ["-map", f"1:s:{index}?", f"-c:s:{selected}", "copy" if ext == ".mkv" else "webvtt" if ext == ".webm" else "mov_text"]
        selected += 1
    if ext == ".mkv":
        result += ["-map", "1:t?", "-c:t", "copy"]
    result += ["-map_metadata", "1"]
    return result


def write_chapters(src, start, duration, target):
    def escape(value):
        return str(value).replace("\\", "\\\\").replace("=", "\\=").replace(";", "\\;").replace("#", "\\#").replace("\n", "\\\n")
    lines = [";FFMETADATA1"]
    for chapter in src.get("chapters", []):
        begin = max(start, float(chapter.get("start_time", 0)))
        end = min(start+duration, float(chapter.get("end_time", 0)))
        if end <= begin + .0000005:
            continue
        lines += ["[CHAPTER]", "TIMEBASE=1/1000000", f"START={round((begin-start)*1000000)}",
                  f"END={round((end-start)*1000000)}"]
        lines += [escape(key)+"="+escape(value) for key,value in chapter.get("tags",{}).items()]
    target.write_text("\n".join(lines)+"\n",encoding="utf-8")


class StreamValidationFailed(RuntimeError):
    pass


class EncodeFailed(RuntimeError):
    pass


class EncodePaused(Exception):
    pass


def check_encode_pause(pause_file):
    if pause_file and Path(pause_file).exists():
        raise EncodePaused


DISK_FULL = re.compile(r"no space left on device|not enough space on the disk|the disk is full", re.I)


def output_disk_full(folder):
    return DiskSpacePaused(f"成片所在的磁盘空间不足（输出目录：{folder.resolve()}）。释放空间后点继续；已完成的增强和补帧片段会保留。")


def encode_with_progress(command, checkpoint, stall_timeout, pause_file=None):
    """Report real encoded frames/bytes/time so long CPU exports remain observable."""
    command = command[:1] + FFMPEG_PROGRESS_ARGS + command[1:]
    last=[time.monotonic()]
    duration=max(.000001,checkpoint["duration"])
    with tempfile.TemporaryFile() as errors:
        process=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=errors,creationflags=CREATE_FLAGS)
        def read_progress():
            parser = FFmpegProgress()
            for raw in iter(process.stdout.readline, b""):
                if (current := parser.feed(raw.decode("utf-8", "replace").strip())) is not None:
                    frame, elapsed_us, _ = current
                    last[0] = time.monotonic()
                    emit("NRJOB", {"frame":checkpoint["total_frames"],"total_frames":checkpoint["total_frames"],
                         "encoded_frame":frame,"encoded_seconds":elapsed_us / 1000000,
                         "progress":min(99,95+int(4 * elapsed_us / 1000000 / duration)),"phase":"encoding",
                         "message":"正在合并已编码片段和音轨…" if checkpoint.get("stream") else "正在编码导出视频…"})
        reader=threading.Thread(target=read_progress,daemon=True)
        reader.start()
        try:
            while process.poll() is None:
                check_encode_pause(pause_file)
                if time.monotonic()-last[0]>max(300,stall_timeout):
                    raise RuntimeError("视频编码长时间没有输出进展；增强片段已保留，可更换编码后继续导出。")
                try:
                    process.wait(timeout=.1)
                except subprocess.TimeoutExpired:
                    pass
            reader.join(timeout=5)
            if process.returncode:
                errors.seek(0)
                raise EncodeFailed(errors.read().decode("utf-8","replace")[-5000:])
        finally:
            if process.poll() is None:process.kill();process.wait()
            reader.join(timeout=2)
            process.stdout.close()


def concat_input(work, segments, filename="segments.ffconcat"):
    concat = work / filename
    lines = ["ffconcat version 1.0"]
    for segment in segments:
        path = segment["path"].replace("'", "'\\''")
        # Round boundaries, not durations, to avoid cumulative drift in long concatenations.
        duration = round(segment["end"] * 1000000) - round(segment["start"] * 1000000)
        lines += [f"file '{path}'", f"duration {duration/1000000:.6f}"]
    concat.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ["-f", "concat", "-safe", "0", "-i", str(concat)]


def double_rate(src, timestamps):
    if len(timestamps) < 2:
        return None
    # Containers may round the frame durations used for avg_frame_rate. Trust a
    # nominal cadence only when it agrees with the actual frame timestamps.
    for value in dict.fromkeys((src.get("nominal_rate"), src["rate"])):
        if value:
            rate = Fraction(value)
            period = 1.0 / float(rate)
            if all(abs(stamp - timestamps[0] - index * period) <= .001
                   for index, stamp in enumerate(timestamps)):
                return str(rate * 2)
    return None


def delivered_source_times(relative_times, src, timing, interpolation_rate=None):
    if interpolation_rate:
        step = Fraction(2) / Fraction(interpolation_rate)
        return [round(float(index * step), 6) for index in range(len(relative_times))]
    return relative_times if timing == "preserve" else [round(round(stamp*src["fps"])/src["fps"],6) for stamp in relative_times]


def interpolate_master(args, src, checkpoint, work, ffmpeg, ffprobe, backend, rate, out_dimensions):
    # shortcut: FRUC keeps a stateful scene detector; split only after boundary equivalence is measured on RTX 30.
    discard_video_partial(work / "doubled.partial.nut")  # An interrupted worker cannot remove its in-flight file.
    segments = checkpoint["segments"]
    groups = [[part] for part in segments] if backend == "vfg" else [segments]
    pixel = checkpoint["pixel_format"]
    width, height = out_dimensions
    signature = [backend, rate, width, height, pixel, checkpoint["dimensions"], args._gpu_luid,
                 *[digest(path) for path in nvidia_video.effect_files(backend)]]
    output, offset, reused = [], 0, 0
    overall = checkpoint["total_frames"]
    for index, parts in enumerate(groups):
        # VFG operates on explicit frame pairs. Look ahead one input frame and
        # keep its generated midpoint, but never write that next original twice.
        following = groups[index + 1][:1] if index + 1 < len(groups) else []
        inputs = parts + following
        count = sum(part["frames"] for part in parts)
        target = work / f"doubled-{index:05}.nut"
        key = signature + [count, *[part["sha256"] for part in inputs]]
        reused += interpolate_chunk(args, src, work, ffmpeg, ffprobe, backend, rate, out_dimensions,
                                    checkpoint, inputs, target, key, count, offset, overall, bool(following))
        output.append({"path": target.name, "start": 0, "end": count * 2 / float(Fraction(rate))})
        offset += count
    return output, reused


def interpolate_chunk(args, src, work, ffmpeg, ffprobe, backend, rate, dimensions,
                      checkpoint, inputs, target, key, count, offset, overall, lookahead):
    partial = work / "doubled.partial.nut"
    validation = target.with_suffix(".json")
    if target.is_file() and validation.is_file() and target.resolve().parent == validation.resolve().parent == work:
        try:
            previous = json.loads(validation.read_text(encoding="utf-8"))
            if isinstance(previous, dict) and previous.get("key") == key and previous.get("sha256") == digest(target):
                return count
        except (OSError, ValueError):
            pass
    check_interpolation(work, args.pause_file)
    target.unlink(missing_ok=True)
    validation.unlink(missing_ok=True)
    width, height = dimensions
    pixel = checkpoint["pixel_format"]
    ipc_pixel = "bgra" if backend == "fruc" else pixel
    decode = [ffmpeg, "-v", "error", *concat_input(work, inputs), "-map", "0:v:0",
              "-an", "-fps_mode", "passthrough", "-frames:v", str(count + lookahead)]
    if tuple(checkpoint["dimensions"]) != dimensions:
        decode += ["-vf", f"scale={width}:{height}:flags={nv.SWS}"]
    decode += ["-pix_fmt", ipc_pixel, "-f", "rawvideo", "-"]
    tag = nv.colour_tags(src)
    filters = (f"trim=end_frame={count * 2},format={'bgra' if pixel == 'rgba' else pixel},"
               f"setparams=colorspace=gbr:color_primaries={tag[1]}:color_trc={tag[2]}:range=pc")
    encode = [ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", ipc_pixel, "-s", f"{width}x{height}",
              "-framerate", rate, "-i", "-", "-vf", filters, "-c:v", "ffv1", "-g", "1", "-f", "nut", str(partial)]
    emit("NRJOB", {"frame": offset, "total_frames": overall, "progress": 94, "phase": "interpolation", "message": "正在补帧 ×2"})
    try:
        monitor_pipeline([decode, vfx_command(args, backend, pixel, dimensions, source_fps=src["fps"]), encode],
                         count, offset, 0, overall, args, interpolation_work=work)
        probe = probe_checkpoint(ffprobe, partial)
        if (int(probe.get("nb_read_frames", 0)), probe.get("width"), probe.get("height")) != (count * 2, width, height):
            raise RuntimeError("补帧输出的帧数或尺寸校验失败，原始增强片段仍可复用。")
        if pixel == "rgba64le" and not high_precision(probe):
            raise RuntimeError("补帧输出意外降低精度，未导出低精度结果。")
        sha256 = digest(partial)
        partial.replace(target)
        atomic_json(validation, {"key": key, "sha256": sha256})
    finally:
        discard_video_partial(partial)
    return 0


def export_video(args, src, checkpoint, work, ffmpeg, out_dimensions):
    ext = Path(args.out).suffix.lower()
    codec = nv.resolve_codec(args.codec)
    fallback = {
        "h264_nvenc": "h264_cpu",
        "hevc_nvenc": "prores" if ext == ".mov" else "av1_svt",
        "av1_nvenc": "av1_svt",
    }.get(codec)
    started = time.monotonic()
    try:
        export_video_attempt(args, src, checkpoint, work, ffmpeg, out_dimensions, ext, codec)
    except EncodeFailed as err:
        # FFmpeg labels encoder failures with the exact encoder; mux and I/O errors should surface unchanged.
        encoder_error = rf"\[(?:enc:)?{codec}\s+@|Unknown encoder '{codec}'"
        if checkpoint.get("stream") or not fallback or not re.search(encoder_error, str(err), re.I):
            raise
        emit("NRINFO", {"message": f"{codec} 编码失败，正在使用 {fallback} 重新导出；已增强的片段无需重算。"})
        print(str(err), file=sys.stderr, flush=True)
        codec = fallback
        export_video_attempt(args, src, checkpoint, work, ffmpeg, out_dimensions, ext, codec)
    return (time.monotonic() - started) * 1000, codec


def export_video_attempt(args, src, checkpoint, work, ffmpeg, out_dimensions, ext, codec):
    if codec not in nv.CONTAINERS.get(ext, set()):
        raise ValueError("所选编码与输出容器不兼容。")
    tags = nv.colour_tags(src)
    encoded = copy.copy(args)
    hdr = src["trc"] in {"smpte2084", "arib-std-b67"}
    tone_map = hdr and codec.startswith("h264_")
    if hdr and not tone_map:
        encoded.bit_depth = 10
    if tone_map:
        tags = ("bt709", "bt709", "bt709")
        emit("NRINFO", {"message": "H.264 使用明确映射后的 SDR；HDR 高精度增强片段仍保留，可改选 10-bit 编码导出 HDR。"})
    flags, pixel = nv.video_args(codec, encoded, *out_dimensions, tags)
    if codec == "ffv1" and checkpoint["pixel_format"] == "rgba64le":
        pixel = "rgba64le"
    doubled = checkpoint.get("interpolation_rate")
    master = concat_input(work, checkpoint.get("interpolation_chunks") or checkpoint["segments"])
    # Rebuild the exact cadence rather than inheriting concat's rounded durations.
    filters = [f"settb=1/({doubled})", "setpts=N"] if doubled else []
    if tone_map:
        filters.append(sdr_proxy_filter({**src,"primaries":checkpoint.get("working_primaries",src["primaries"])}))
    filters += delivery_filters(src, tags, out_dimensions if doubled else checkpoint["dimensions"], out_dimensions, pixel)
    duration = checkpoint["duration"]
    command = [ffmpeg, "-y", "-v", "error", *master,
               "-ss", f"{checkpoint['source_start']:.6f}", "-i", args.inp]
    if args.preserve_media:
        chapters = work / "chapters.ffmetadata"
        write_chapters(src,checkpoint["source_start"],duration,chapters)
        command += ["-f","ffmetadata","-i",str(chapters)]
    stream = checkpoint.get("stream")
    if stream:
        command += ["-map", "0:v:0"]
        flags = ["-c:v", "copy"]
    elif hdr and not tone_map:
        # FFmpeg blend copies AVFrame properties from its first input. Use the
        # original source as a metadata/timing donor and the enhanced lossless
        # pixels as the second input. Opacity zero copies those pixels without
        # reintroducing source content, while retaining HDR frame side data.
        width,height=checkpoint["dimensions"]
        properties=("sidedata=mode=delete:type=DISPLAYMATRIX,"
                    "sidedata=mode=delete:type=DOVI_RPU_BUFFER,sidedata=mode=delete:type=DOVI_METADATA,"
                    "sidedata=mode=delete:type=DYNAMIC_HDR_PLUS,sidedata=mode=delete:type=DYNAMIC_HDR_VIVID")
        graph=(f"[1:v:{src.get('video_ordinal',0)}]setpts=PTS-STARTPTS,{properties},scale={width}:{height}:flags=bilinear,format=gbrap16le[properties];"
               f"[0:v:0]format=gbrap16le[pixels];"
               "[properties][pixels]blend=all_mode=normal:all_opacity=0:shortest=1:repeatlast=0[master];"
               f"[master]{','.join(filter(None,filters))}[delivery]")
        command += ["-filter_complex",graph,"-map","[delivery]"]
    else:
        command += ["-map","0:v:0","-vf", ",".join(filter(None, filters))]
    command += media_args(src, ext, args, checkpoint["source_start"], duration)
    if args.preserve_media:
        command += ["-map_chapters","2"]
    command += ["-fps_mode", "passthrough" if args.timing == "preserve" else "cfr"]
    if args.timing == "cfr":
        command += ["-r", checkpoint.get("interpolation_rate") or src["rate"]]
    elif ext in {".mp4", ".mov"}:
        command += ["-video_track_timescale", "1000000"]
    if args.timing == "preserve" and not stream:
        command += ["-enc_time_base", "1/1000000"]
    command += flags + ["-t", f"{duration:.6f}"]
    if ext in {".mp4", ".mov"}:
        command += ["-movflags", "+faststart"]
    output = Path(args.out)
    temporary = output.with_name(f"{EXPORT_PARTIAL_PREFIX}{uuid.uuid4().hex}{ext}")
    command.append(str(temporary))
    if args.dry_run:
        print("export: " + subprocess.list2cmdline(command))
        return
    emit("NRJOB", {"frame": checkpoint["total_frames"], "total_frames": checkpoint["total_frames"],
                   "progress": 95, "phase": "encoding", "message": "正在合并已编码片段和音轨…" if stream else "增强片段已完成，正在封装导出…"})
    try:
        check_encode_pause(args.pause_file)
        # Only reject a volume with no space here: final size is codec- and content-dependent.
        if shutil.disk_usage(output.parent).free == 0:
            raise output_disk_full(output.parent)
        try:
            encode_with_progress(command, checkpoint, args.stall_timeout, args.pause_file)
        except EncodeFailed as exc:
            if DISK_FULL.search(str(exc)):
                raise output_disk_full(output.parent) from exc
            raise
        check_encode_pause(args.pause_file)
        if stream:
            times = json.loads((work/"frame-map.json").read_text(encoding="utf-8"))["result_times"]
            validate_stream(nv.find_tool("ffprobe"), temporary, stream, src, times, segment=False)
            check_encode_pause(args.pause_file)
        try:
            temporary.replace(output)
        except OSError as exc:
            if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112):
                raise output_disk_full(output.parent) from exc
            raise
    finally:
        discard_video_partial(temporary)


def add_stage_times(target, values):
    for name, value in values.items():
        if isinstance(value, (int, float)):
            target[name] = target.get(name, 0) + value


def engine_timings(metrics, runs):
    """Report only work done in this run, including warmup and restored tails."""
    for key in ("stack_processing_ms", "stack_processed_frames", "stack_processing_fps", "stack_fence_waits",
                "direct_readback_frames", "motion_backend"):
        metrics.pop(key, None)
    if not runs:
        return
    engines = [run.get("engine", {}) for run in runs]
    if all("direct_readback_frames" in part for part in engines):
        metrics["direct_readback_frames"] = sum(part["direct_readback_frames"] for part in engines)
    if not metrics.get("nr_layers"):
        backends = {part.get("motion_backend") for part in engines}
        if None not in backends:
            metrics["motion_backend"] = backends.pop() if len(backends) == 1 else "mixed"
        return
    if any(run.get("stack_mode") != "resident" for run in runs):
        return
    elapsed = sum(row["wall_ms"] for row in metrics["nr_layers"])
    frames = sum(part["frames"] for part in engines)
    if elapsed > 0 and frames:
        metrics.update(stack_processing_ms=elapsed, stack_processed_frames=frames,
                       stack_processing_fps=1000 * frames / elapsed)
    if all("stack_fence_waits" in part for part in engines):
        metrics["stack_fence_waits"] = sum(part["stack_fence_waits"] for part in engines)


def run_pipeline(args):
    layers = getattr(args, "nr_layers", [])
    if layers:
        # Match Studio's key when the edge-aware option has no effect.
        layers = args.nr_layers = [dict(row, edge_aware=row["edge_aware"] and row["render_scale"] < 1)
                                   for row in layers]
    if layers and args.nr_motion_vis:
        raise ValueError("使用串联配方时请关闭光流可视化。")
    if not 1 <= args.segment_seconds <= 60 or not 0 <= args.warmup_frames <= 120 or not 0<=args.seam_seconds<=1:
        raise ValueError("片段长度或预热帧数无效。")
    if not 15 <= args.stall_timeout <= 3600:
        raise ValueError("无进度超时应在 15–3600 秒之间。")
    ffmpeg, ffprobe = nv.find_tool("ffmpeg"), nv.find_tool("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("缺少 ffmpeg 或 ffprobe，请重新解压完整安装包。")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.TemporaryDirectory(prefix="dlss-video-") if not args.work_dir else None
    try:
        work = Path(args.work_dir or temporary.name).resolve()
        work.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        ext = Path(args.out).suffix.lower()
        if nv.resolve_codec(args.codec) not in nv.CONTAINERS.get(ext, ()):
            raise ValueError("所选编码与输出容器不兼容。")
        # Exports always use a fresh probe and full SHA-256 checks. Run tool
        # hashing alongside the source probe and source hash.
        with ThreadPoolExecutor(max_workers=2) as hashes:
            tools = {"ffprobe": hashes.submit(digest, ffprobe), "ffmpeg": hashes.submit(digest, ffmpeg)}
            src = nv.probe(ffprobe, args.inp, cache=False)
            nv.validate_audio(ext[1:], args.audio, [s.get("codec_name") for s in src.get("audio_streams", [])],
                              args.preserve_media)
            source_hash = digest(args.inp,progress=lambda done,total:emit("NRINFO",{"phase":"source_hash","bytes":done,"total_bytes":total}))
            media_tools = {name: future.result() for name, future in tools.items()}
        probe_ms = (time.monotonic() - started) * 1000
        if args.start < 0 or args.start >= src["duration"] or args.duration < 0 or args.duration and args.start + args.duration > src["duration"] + .001:
            raise ValueError("视频选区超出素材范围。")
        raw_pixel = "rgba64le" if high_precision(src) or len(layers) > 1 else "rgba"
        if len(layers) > 1:
            args._stack_cache_bytes = sum(path.stat().st_size for path in (work / "nr").glob("segment-*/model.nrvc"))
        transfer = "pq" if src["trc"] == "smpte2084" else "hlg" if src["trc"] == "arib-std-b67" else "sdr"
        if transfer != "sdr" and src.get("primaries") == "unknown":
            emit("NRINFO",{"message":"HDR 素材未标明色域，本次明确按 BT.2020 处理。"})
        if any(any(word in data.get("side_data_type","").lower() for word in ("dovi","dolby","dynamic hdr")) for data in src.get("side_data",[])):
            emit("NRINFO",{"message":"增强导出保留静态 HDR 色彩与亮度元数据；不复用原画专属的动态 HDR/Dolby Vision 映射。"})
        desired = nv.output_size(src, args.nr_width, args.nr_height, args.nr_scale, args.nr_fit)
        dimensions = nv.tool_size(src, *desired)
        profile = getattr(args, "nvidia_profile", None)
        args._gpu_luid = getattr(args, "gpu_luid", "")
        if not profile:
            profile, args._gpu_luid = nvidia_video.cli_adapter(args.adapter)
        capabilities = nvidia_video.capabilities(profile)
        # The existing HDR metadata path is unchanged until the coupled effects are validated.
        args._vsr = (capabilities["upscale"] and transfer == "sdr" and not args.nr_motion_vis
                     and min(src["w"], src["h"]) >= 360 and dimensions == desired
                     and dimensions != (src["w"], src["h"]))
        if args._vsr:
            emit("NRINFO", {"message": "分辨率放大使用 NVIDIA Maxine VSR High。"})
        controls = {k: v for k, v in vars(args).items() if k.startswith("nr_")}
        if len(layers) < 2 or controls.get("nr_stack_mode") == "auto":
            controls.pop("nr_stack_mode", None)
        if layers:
            # The explicit stack replaces the legacy single-layer knobs.
            for key in layers[0]:
                controls.pop("nr_" + key, None)
        else:
            controls.pop("nr_layers", None)
        signature = {"version": PIPELINE_VERSION, "source": source_hash, "application": args.render_key,
                     "pixel_format": raw_pixel, "transfer": transfer, "dimensions": dimensions,
                     "working_primaries":working_primaries(src),
                     "media_tools":media_tools,
                     "segment_seconds": args.segment_seconds, "warmup_frames": args.warmup_frames,
                     "seam_seconds":args.seam_seconds,"seam_policy":"same-source-frame-prediction-crossfade-v1",
                     "range": [args.start, args.duration, args.frames],
                     "model": controls,
                     "engine_sha256": digest(args.exe)}
        if args._vsr:
            signature["upscale"] = [digest(path) for path in nvidia_video.effect_files("vsr")]
        post_fields={"nr_detail","nr_color","nr_stability","nr_protect","nr_protect_skin","nr_protect_highlights","nr_edge_aware","nr_protect_subtitles","nr_hdr","nr_cache_key"}
        # process_layers adds the current model and its full upstream prefix.
        model_controls = {key: value for key, value in controls.items() if key not in post_fields and key != "nr_layers"}
        if args.nr_cache_key and args.render_key:
            # Studio has verified the selected DLL, GPU and runtime separately.
            args._nr_model_key=args.nr_cache_key
        else:
            try:
                runtime = cli_runtime_identity(args)
            except (OSError, RuntimeError, ValueError):
                # An unknown runtime is never interchangeable with a previous
                # unknown one, including the native pre-composite frame cache.
                runtime = uuid.uuid4().hex
                emit("NRINFO", {"message": "无法核实完整运行环境，本次不复用已有的增强段或模型预测。"})
            signature["cli_runtime"] = runtime
            args._nr_model_key=digest_json({"source":source_hash,"engine":signature["engine_sha256"],
                    "runtime":runtime, "cache_key":args.nr_cache_key,
                    "model":model_controls,"pixel_format":raw_pixel,"transfer":transfer,"dimensions":dimensions,
                    "working_primaries":working_primaries(src),"media_tools":media_tools})
        checkpoint_path, timeline_path = work / "checkpoint.json", work / "timeline.json"
        timeline_started = time.monotonic()
        scan_ms = 0.0
        timeline_source = "checkpoint"
        # A validated job-local timeline is already durable. Don't rewrite
        # either map or rescan the upload on every pause/resume or re-encode.
        timeline = read_timeline_cache(timeline_path, source_hash, media_tools["ffprobe"])
        if timeline is None:
            source_cache = owned_timeline_path(args.inp)
            if source_cache is not None:
                timeline = read_timeline_cache(source_cache, source_hash, media_tools["ffprobe"])
                timeline_source = "source_cache"
            scanned = timeline is None
            if scanned:
                scan_started = time.monotonic()
                timeline = hardware_timeline(ffmpeg, args.inp, src)
                timeline_source = "nvdec" if timeline else "ffprobe"
                if not timeline:
                    timeline = source_timeline(ffprobe, args.inp, src)
                scan_ms = (time.monotonic() - scan_started) * 1000
            saved = timeline_payload(timeline, source_hash, media_tools["ffprobe"])
            atomic_json(timeline_path, saved)
            if scanned and source_cache is not None:
                try:
                    atomic_json(source_cache, saved)
                except OSError:
                    emit("NRINFO",{"message":"源素材时间轴缓存暂时无法保存，本次处理继续使用已校验时间轴。"})
        timeline_ms = (time.monotonic() - timeline_started) * 1000
        timeline_metrics = dict(source_probe_ms=probe_ms, timeline_probe_ms=timeline_ms,
                                timeline_scan_ms=scan_ms, timeline_source=timeline_source)
        plan = plan_segments(timeline, args.start, args.duration, args.segment_seconds, args.warmup_frames, args.frames)
        overlap=min(30,max(2,round(src["fps"]*args.seam_seconds))) if args.seam_seconds else 0
        for segment in plan:
            segment["render_stop"]=min(plan[-1]["stop"],segment["stop"]+overlap)
        native = (src["w"], src["h"])
        size = native if args._vsr else dimensions
        mode = getattr(args, "nr_stack_mode", "auto")
        counts = (part["render_stop"] - part["warm_first"] for part in plan)
        args._stack_mode = choose_stack_mode(layers, native, size, counts,
                                             protect_subtitles=args.nr_protect_subtitles, mode=mode)
        if mode == "resident" and len(layers) > 1 and args._stack_mode != mode:
            emit("NRINFO", {"message": "原生放大、字幕保护或零融合层需要逐层处理，本次改用串行模式。"})
        selected_times = timeline["pts"][plan[0]["first"]:plan[-1]["stop"]]
        requested = getattr(args, "frame_interpolation", False) and not args.nr_motion_vis
        backend = capabilities["interpolation"]
        rate = double_rate(src, selected_times) if requested and transfer == "sdr" else None
        # FRUC converts 8-bit SDR sources to BGRA only after the last layer.
        can_interpolate = rate and backend and (backend != "fruc" or not high_precision(src))
        compact = desired if can_interpolate and backend == "vfg" and all(d < n for d, n in zip(desired, dimensions)) else None
        args._stream = stream_profile(args, src, plan, dimensions, desired, ffprobe)
        if args._stream:
            direct = ext == ".mp4" and work.stat().st_dev == Path(args.out).parent.stat().st_dev
            if args.checkpoint_mode == "append" and not direct:
                raise ValueError("直接追加需要 MP4 格式，断点目录和成片必须位于同一磁盘。")
            if direct and args.checkpoint_mode in ("auto", "append"):
                args._stream["append"] = {"version": 1, "audio": args.audio, "bitrate": args.audio_bitrate,
                                          "preserve_media": args.preserve_media}
                emit("NRINFO", {"message": "直接追加 MP4。每段写入后提交断点，完成时只写索引。"})
            else:
                emit("NRINFO", {"message": "边增强边编码。每段校验后保存，最终合并时直接复制视频流。"})
            signature["stream"] = args._stream
        if compact:
            signature["visible_dimensions"] = compact
        render_key = hashlib.sha256(json.dumps(signature, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        checkpoint = None
        if args.resume and checkpoint_path.exists():
            try:
                candidate = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                if (candidate.get("stream_fallback_key") == render_key and args._stream
                        and args.checkpoint_mode == "auto" and not candidate.get("stream")):
                    args._stream = None
                    signature.pop("stream")
                    render_key = hashlib.sha256(json.dumps(signature, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                if candidate.get("render_key") == render_key and candidate.get("stream") == args._stream:
                    checkpoint = candidate
            except (OSError, ValueError):
                pass
        if checkpoint is None:
            checkpoint = {"version": 1, "render_key": render_key, "application_render_key": args.render_key,
                          "pipeline": PIPELINE_VERSION, "source": {"sha256": source_hash,"color":nv.colour_tags(src),"hdr_side_data":src.get("side_data",[])},
                          "source_start": plan[0]["source_start"], "duration": plan[-1]["end"],
                          "total_frames": sum(segment["frames"] for segment in plan),
                          "pixel_format": raw_pixel, "transfer": transfer, "dimensions": list(compact or dimensions),
                          "working_primaries":working_primaries(src),
                          "segments": [], "metrics": {}}
        if args._stream:
            checkpoint["stream"] = args._stream
        if layers:
            checkpoint["nr_layers"] = layers
        if len(layers) > 1:
            if mode == "auto" and checkpoint["segments"]:
                # A short tail or a resource change must never switch an
                # existing movie between resident and serial computation.
                args._stack_mode = checkpoint["segments"][0].get("metrics", {}).get("stack_mode", "serial")
            elif mode == "auto" and checkpoint.get("stack_fallback"):
                args._stack_mode = "serial"
            if args._stack_mode == "serial":
                plan = serial_plan(args, timeline, plan, size, src["fps"], overlap, checkpoint)
            else:
                emit("NRINFO", {"message": f"启用 {len(layers)} 层常驻处理，层间无需写入临时帧。"})
        relative_times = [round(stamp-checkpoint["source_start"], 6) for stamp in selected_times]
        frame_map = {"version":1, "actual_start":checkpoint["source_start"],
                    "source_pts_origin":timeline["origin"], "source_times":selected_times,
                    "result_times":delivered_source_times(relative_times, src, args.timing, rate if can_interpolate else None),
                    "timing":args.timing}
        atomic_json(work/"frame-map.json", frame_map)
        checkpoint.update(actual_start=checkpoint["source_start"], source_pts_origin=timeline["origin"], timeline_file="frame-map.json")
        writer = None
        if args._stream and args._stream.get("append") and not args.dry_run:
            writer = mp4_append.AppendFile(work, render_key)
            output = Path(args.out)
            sealed = checkpoint.pop("sealed", None)
            if (sealed and not writer.path.exists() and output.is_file()
                    and output.stat().st_size == sealed["bytes"] and digest(output) == sealed["sha256"]):
                # The last rename succeeded, even if the worker died before notifying Studio.
                metrics = dict(checkpoint["metrics"], **timeline_metrics, reused_frames=checkpoint["total_frames"],
                               nr_evaluated_frames=0, initialization_ms=0, render_wall_ms=0, encode_wall_ms=0,
                               engine_stage_ms={}, engine_gpu_stage_ms={}, total_wall_ms=(time.monotonic()-started)*1000)
                engine_timings(metrics, [])
                metrics["validation_ms"] = 0
                for row in metrics.get("nr_layers", []):
                    for field in ("nr_evaluated_frames", "frames", "wall_ms", "initialization_ms", "reset_count"):
                        row[field] = 0
                atomic_json(checkpoint_path, dict(checkpoint, sealed=sealed, metrics=metrics))
                emit("NRMETRICS", metrics)
                emit("NRJOB", {"frame": checkpoint["total_frames"], "total_frames": checkpoint["total_frames"],
                               "progress": 100, "phase": "done", "message": "已校验追加完成的 MP4。"})
                return 0
            committed = writer.recover(checkpoint["segments"], lambda n: emit("NRINFO", {"phase": "checkpoint_hash", "bytes": n}))
            if len(committed) != len(checkpoint["segments"]):
                emit("NRINFO", {"message": "已回退至最后一个完整的 MP4 断点，后续片段将重新处理。"})
            checkpoint["segments"] = committed
        existing = {segment["index"]: segment for segment in checkpoint["segments"]}
        completed, reused, render_ms, reused_indexes = [], 0, 0.0, set()
        recovered = []
        verified = checkpoint_reader()
        while len(completed) < len(plan):
            segment = plan[len(completed)]
            previous = existing.get(segment["index"])
            if previous and args.pause_file and Path(args.pause_file).exists():
                emit("NRSTATE", {"status": "paused", "completed_frames": sum(s["frames"] for s in completed)})
                return PAUSED
            valid = (previous and previous.get("completed") and previous.get("frames") == segment["frames"]
                     and previous.get("metrics", {}).get("stack_mode", "serial") == args._stack_mode
                     and previous.get("source_start") == segment["source_start"]
                     and previous.get("source_end") == segment["source_end"])
            if valid and args._stream:
                valid = (previous.get("path") == (writer.path.name if writer else f"encoded-{segment['index']:06d}.mp4")
                         and previous.get("checkpoint_mode") == "stream"
                         and previous.get("index") == segment["index"]
                         and previous.get("raw_path") in (None, f"tail-{segment['index']:06d}.nut"))
            if valid:
                path = work / previous["path"]
                if not writer:
                    valid = path.is_file() and path.resolve().parent == work and verified(path) == previous.get("sha256")
                if valid and (raw_name := previous.get("raw_path")):
                    if raw_name == previous["path"]:
                        valid = previous.get("raw_sha256") == previous["sha256"]
                    else:
                        raw_path = work / raw_name
                        valid = raw_path.is_file() and raw_path.resolve().parent == work and verified(raw_path) == previous.get("raw_sha256")
                    if writer and not valid:
                        previous.pop("raw_path", None)
                        valid = True  # Regenerate the missing overlap only if another segment needs it.
                if valid and previous.get("seam_frames"):
                    predecessor=completed[-1] if completed else None
                    valid=bool(predecessor and previous.get("seam_source_sha256")==predecessor.get("raw_sha256",predecessor.get("sha256")))
            if valid:
                if args._stream and not previous.get("raw_path") and previous.get("raw_sha256"):
                    # A force-quit can occur between manifest replacement and tail deletion.
                    orphan = work / f"tail-{segment['index']:06d}.nut"
                    if orphan.is_file() and verified(orphan) == previous["raw_sha256"]:
                        discard_video_partial(orphan)
                completed.append(previous)
                # Repair can regenerate a tail before an otherwise valid cached successor.
                if args._stream and len(completed) > 1 and completed[-2].get("raw_path"):
                    commit_segment(checkpoint_path, checkpoint, completed)
                reused += segment["frames"]
                reused_indexes.add(segment["index"])
                continue
            if writer and previous:
                raise RuntimeError("已提交的 MP4 断点与分段计划不一致，未修改成片。")
            if getattr(args, "post_only", False):
                emit("NRSTATE", {"status": "paused", "reason": "runtime_unstable",
                     "message": "增强片段缺失或校验失败；NVIDIA 模型配置稳定后才能重算。"})
                return PAUSED
            if args.pause_file and Path(args.pause_file).exists():
                checkpoint["segments"] = completed
                checkpoint["metrics"].update(reused_frames=reused)
                atomic_json(checkpoint_path, checkpoint)
                emit("NRSTATE", {"status": "paused", "completed_frames": sum(s["frames"] for s in completed)})
                return PAUSED
            if not args.dry_run:
                if writer:
                    # An interrupted append may already have renamed the *outgoing*
                    # seam. Only the last committed predecessor's tail is live.
                    discard_video_partial(work / "first-tracks.partial.mp4")
                    discard_video_partial(work / f"encoded-{segment['index']:06d}.mp4")
                    discard_video_partial(work / f"tail-{segment['index']:06d}.nut")
                if args._stream:
                    # Reclaim interrupted writes before checking free space for a retry.
                    discard_video_partial(work / f"encoded-{segment['index']:06d}.partial.mp4")
                    discard_video_partial(work / f"segment-{segment['index']:06d}-1.partial.nut")
                require_render_space(work, segment, completed[-1] if completed else None, raw_pixel, dimensions, compact,
                                     layers=layers if args._stack_mode == "serial" else (), size=size,
                                     streaming=bool(args._stream))
                if not completed and can_interpolate:
                    require_space(work, MIN_INTERPOLATION_FREE_BYTES, "补帧")
                if len(completed) == 1 and not existing:
                    warn_remaining_space(work, completed[0], checkpoint["total_frames"] - completed[0]["frames"])
                if args._stream and completed and prediction_frames(completed[-1]) and not completed[-1].get("raw_path"):
                    args._progress_origin = None
                    recovery = restore_stream_tail(args, src, timeline, completed[-1], work, ffmpeg, ffprobe,
                                                   raw_pixel, transfer, dimensions, plan, verified)
                    render_ms += recovery["wall_ms"]
                    recovered.append(recovery)
            attempt_started = time.monotonic()
            args._progress_origin = (reused, attempt_started - render_ms / 1000)
            try:
                value = render_segment(args, src, timeline, segment, work, ffmpeg, ffprobe, raw_pixel, transfer,
                                       dimensions, plan, completed[-1] if completed else None, verified=verified, compact=compact)
                if writer:
                    source = work / value["path"]
                    value["video_bytes"] = value["bytes"]
                    if not completed:
                        source = append_first_tracks(args, src, checkpoint, work, ffmpeg, ffprobe, value, relative_times)
                    writer.append(source, value)
                    value["metrics"]["wall_ms"] = (time.monotonic() - attempt_started) * 1000
            except RuntimeError as exc:
                if DISK_FULL.search(str(exc)):
                    raise DiskSpacePaused("写入增强片段时磁盘空间不足。已保留完成片段，释放空间后可继续。") from exc
                if args._stream and not completed and not existing and args.checkpoint_mode == "auto":
                    encoder = re.escape(args._stream["codec"])
                    if isinstance(exc, StreamValidationFailed) or re.search(
                            rf"\[(?:enc:)?{encoder}\s+@|Unknown encoder '{encoder}'", str(exc), re.I):
                        emit("NRINFO", {"message": "首段无法使用分段编码，切换至无损断点并重新检查磁盘空间。"})
                        print(str(exc), file=sys.stderr, flush=True)
                        render_ms += (time.monotonic() - attempt_started) * 1000
                        args._stream = writer = None
                        checkpoint.pop("stream")
                        checkpoint["stream_fallback_key"] = render_key
                        signature.pop("stream")
                        checkpoint["render_key"] = hashlib.sha256(json.dumps(signature, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                        continue
                if mode != "auto" or args._stack_mode != "resident" or "NRSTACK_UNAVAILABLE" not in str(exc):
                    raise
                # Switching after a committed segment would mix two different
                # processing paths. Keep those segments and retry after a pause.
                if completed or existing:
                    emit("NRSTATE", {"status": "paused", "reason": "paused",
                         "completed_frames": sum(part["frames"] for part in completed),
                         "message": "常驻视频处理的显存或模型资源不足。已保留完成片段，请释放显存后继续。"})
                    return PAUSED
                render_ms += (time.monotonic() - attempt_started) * 1000
                args._stack_mode = "serial"
                checkpoint["stack_fallback"] = True
                emit("NRINFO", {"message": "常驻资源不足，正在重新核对可用空间并切换到逐层处理。"})
                plan = serial_plan(args, timeline, plan, size, src["fps"], overlap, checkpoint)
                continue
            if args.dry_run:
                return 0
            if checkpoint.get("stack_fallback"):
                value["metrics"]["stack_fallback"] = True
            completed.append(value)
            render_ms += value["metrics"]["wall_ms"]
            checkpoint["metrics"] = {**timeline_metrics,
                                     "render_wall_ms": render_ms, "reused_frames": reused,
                                     "frames": checkpoint["total_frames"]}
            commit_segment(checkpoint_path, checkpoint, completed)
        if args.pause_file and Path(args.pause_file).exists():
            emit("NRSTATE", {"status": "paused", "completed_frames": checkpoint["total_frames"]})
            return PAUSED
        checkpoint["metrics"].update(**timeline_metrics,
                                       render_wall_ms=render_ms, reused_frames=reused, frames=checkpoint["total_frames"])
        checkpoint.pop("interpolation_rate", None)
        checkpoint["metrics"].pop("interpolation_wall_ms", None)
        checkpoint.pop("interpolation_chunks", None)
        checkpoint["metrics"].pop("interpolation_reused_source_frames", None)
        skipped = None
        if requested and not can_interpolate:
            skipped = ("当前素材格式不支持补帧，已保留原始帧率。" if backend
                       else "当前显卡缺少可用的 NVIDIA 补帧组件，已保留原始帧率。")
            emit("NRINFO", {"message": skipped})
        elif requested:
            fx_started = time.monotonic()
            try:
                chunks, reused_interpolation = interpolate_master(args, src, checkpoint, work, ffmpeg, ffprobe, backend, rate, desired)
                if args.pause_file and Path(args.pause_file).exists():
                    raise InterpolationPaused
                checkpoint["interpolation_chunks"] = chunks
                checkpoint["metrics"]["interpolation_reused_source_frames"] = reused_interpolation
            except InterpolationPaused:
                emit("NRSTATE", {"status": "paused", "completed_frames": checkpoint["total_frames"]})
                return PAUSED
            checkpoint["metrics"]["interpolation_wall_ms"] = (time.monotonic() - fx_started) * 1000
            checkpoint["interpolation_rate"] = rate
        if writer:
            checkpoint["metrics"]["encode_wall_ms"], actual_codec = finish_append(
                writer, args, checkpoint, src, ffprobe, relative_times)
        else:
            checkpoint["metrics"]["encode_wall_ms"], actual_codec = export_video(args, src, checkpoint, work, ffmpeg, desired)
        if args.dry_run:
            return 0
        engine_totals, gpu_totals, cached_nr_frames, evaluated_nr_frames, bypassed_nr_frames, initialization_ms = {}, {}, 0, 0, 0, 0.0
        layer_totals = [dict(layer=index+1, preset=row["preset"], render_scale=row["render_scale"],
                             frames=0, nr_evaluated_frames=0, cached_nr_frames=0, bypassed_nr_frames=0,
                             reset_count=0, initialization_ms=0, wall_ms=0) for index, row in enumerate(layers)]
        run_metrics = [s.get("metrics", {}) for s in completed if s["index"] not in reused_indexes] + recovered
        checkpoint["metrics"]["validation_ms"] = sum(s.get("validation_ms", 0) for s in run_metrics)
        for stats in run_metrics:
            for index, engine_metrics in enumerate(stats.get("layers") or [stats.get("engine", {})]):
                if layers:
                    layer = layer_totals[index]
                    for key in ("frames", "nr_evaluated_frames", "cached_nr_frames", "bypassed_nr_frames",
                                "reset_count", "initialization_ms", "wall_ms"):
                        layer[key] += engine_metrics.get(key, 0)
                    for key in ("nr_width", "nr_height"):
                        if key in engine_metrics:
                            layer[key] = engine_metrics[key]
                    backend_used = engine_metrics.get("motion_backend")
                    if backend_used:
                        prior = layer.get("motion_backend", backend_used)
                        layer["motion_backend"] = backend_used if prior == backend_used else "mixed"
                    for key in ("stage_ms", "gpu_stage_ms"):
                        add_stage_times(layer.setdefault(key, {}), engine_metrics.get(key, {}))
            reports = stats.get("layers") if stats.get("stack_mode") != "resident" else None
            for engine_metrics in reports or [stats.get("engine", {})]:
                cached_nr_frames += engine_metrics.get("cached_nr_frames",0)
                bypassed_nr_frames += engine_metrics.get("bypassed_nr_frames",0)
                evaluated_nr_frames += engine_metrics.get("nr_evaluated_frames",max(0,engine_metrics.get("frames",0)-engine_metrics.get("cached_nr_frames",0)-engine_metrics.get("bypassed_nr_frames",0)))
                initialization_ms += engine_metrics.get("initialization_ms",0)
                add_stage_times(engine_totals, engine_metrics.get("stage_ms", {}))
                add_stage_times(gpu_totals, engine_metrics.get("gpu_stage_ms", {}))
        if layers:
            modes = {part["metrics"].get("stack_mode", "serial") for part in completed}
            checkpoint["metrics"]["stack_mode"] = modes.pop() if len(modes) == 1 else "mixed"
            checkpoint["metrics"]["stack_temp_bytes"] = max(
                (m.get("stack_temp_bytes", 0) for m in run_metrics),
                default=0)
            checkpoint["metrics"]["stack_fallback"] = any(part["metrics"].get("stack_fallback") for part in completed)
            checkpoint["metrics"]["layers"] = len(layers)
            checkpoint["metrics"]["nr_layers"] = layer_totals
        engine_timings(checkpoint["metrics"], run_metrics)
        checkpoint["metrics"]["engine_stage_ms"] = engine_totals
        checkpoint["metrics"]["seam_wall_ms"]=sum(segment.get("seam_wall_ms",0) for segment in completed if segment["index"] not in reused_indexes)
        checkpoint["metrics"].update(engine_gpu_stage_ms=gpu_totals,cached_nr_frames=cached_nr_frames,
                nr_evaluated_frames=evaluated_nr_frames,bypassed_nr_frames=bypassed_nr_frames,initialization_ms=initialization_ms,
                engine_timing_note=("stage_ms includes synchronization; gpu_stage_ms is native timestamp timing. "
                    "NR cache writes may overlap frame work; cached-frame readback includes GPU wait. "
                    "Input/output waits measure blocked time on the processing thread, not total I/O. "
                    "Counts include pre-roll. Reused final segments do not count as this-run NR work. "
                    "Resident stack_processing_ms sums layer calls including GPU waits and handoffs. "
                    "Flow submission excludes deferred waits. motion_compute measures GPU LK or NVOFA output filtering, "
                    "excluding the optical flow accelerator. Initialization can overlap previous segment validation."))
        checkpoint["metrics"]["total_wall_ms"] = (time.monotonic() - started) * 1000
        if args._stream:
            checkpoint["metrics"].update(checkpoint_mode="append" if writer else "stream", restored_tails=len(recovered),
                                         encoded_segment_bytes=sum(s["bytes"] for s in completed))
        produced = writer.path if writer else Path(args.out)
        checkpoint["output"] = {"codec": actual_codec, "timing": args.timing, "bytes": produced.stat().st_size}
        if args._stream:
            checkpoint["output"]["checkpoint_mode"] = checkpoint["metrics"]["checkpoint_mode"]
        if writer:
            checkpoint["sealed"] = {"bytes": produced.stat().st_size, "sha256": writer.whole.hexdigest()}
        if args._vsr:
            checkpoint["output"]["upscaler"] = "maxine_vsr_high"
        if requested:
            checkpoint["output"].update(interpolation=backend if not skipped else None,
                                        frame_rate=checkpoint.get("interpolation_rate") or src["rate"])
            if skipped:
                checkpoint["output"]["interpolation_note"] = skipped
        if actual_codec != nv.resolve_codec(args.codec):
            checkpoint["output"]["requested_codec"] = nv.resolve_codec(args.codec)
        checkpoint["output"]["hdr_mode"]="sdr_tonemapped" if transfer!="sdr" and actual_codec.startswith("h264_") else "static_hdr" if transfer!="sdr" else "sdr"
        chunks = checkpoint.pop("interpolation_chunks", [])
        atomic_json(checkpoint_path, checkpoint)
        if writer:
            check_encode_pause(args.pause_file)
            try:
                writer.path.replace(args.out)
            except PermissionError:
                emit("NRSTATE", {"status": "paused", "reason": "paused",
                     "message": "成片文件被占用或无法替换。请关闭占用它的程序并检查目录权限，再继续。已保留完整视频。"})
                return PAUSED
        if chunks:
            for path in [work / name for name in ("doubled.nut", "doubled.json")] + [
                    path for chunk in chunks for path in (work / chunk["path"], (work / chunk["path"]).with_suffix(".json"))]:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    emit("NRINFO", {"message": "补帧临时文件暂时无法清理；成片已完成。"})
        emit("NRMETRICS", checkpoint["metrics"])
        emit("NRJOB", {"frame": checkpoint["total_frames"], "total_frames": checkpoint["total_frames"],
                       "progress": 100, "phase": "done", "message": "视频导出完成"})
        return 0
    except LayerPaused as exc:
        emit("NRSTATE", {"status": "paused", "reason": "paused", "completed_frames": sum(s["frames"] for s in completed),
                         "message": str(exc) or "已在层间暂停。继续时保留已完成片段，当前片段从首层恢复并校验模型缓存。"})
        return PAUSED
    except EncodePaused:
        emit("NRSTATE", {"status": "paused", "reason": "paused",
                         "message": ("MP4 追加已暂停，继续后将补写索引。" if writer else
                                     "封装已暂停，继续后将直接合并已编码的片段。" if args._stream else
                                     "最终编码已暂停，继续后会复用已完成的增强和补帧片段。")})
        return PAUSED
    except OSError as exc:
        if temporary is not None:
            raise
        if isinstance(exc, DiskSpacePaused):
            message = str(exc)
        elif exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112):
            message = "磁盘空间不足。请释放空间后继续，系统会重新检查已保存的片段。"
        else:
            raise
        emit("NRSTATE", {"status": "paused", "reason": "disk_space", "message": message})
        return PAUSED
    finally:
        discard_prepared_segment(args)
        if temporary:
            temporary.cleanup()
