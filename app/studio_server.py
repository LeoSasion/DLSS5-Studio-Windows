"""Local Studio API: recoverable jobs, bounded logs and cancellable render pipelines."""
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Literal, get_args

import render_engine as engine
import nvidia_video
import nr_video
from gpu_runtime import GpuRuntime


def check_nvenc(codec):
    try:
        ffmpeg = engine.find_tool("ffmpeg")
        if not ffmpeg:
            return False
        pixel = "nv12" if codec == "h264_nvenc" else "p010le"
        return subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
            "color=s=640x360:r=24:d=0.05", "-frames:v", "1", "-pix_fmt", pixel, "-c:v", codec, "-f", "null", "-"],
            capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def probe_encoders():
    codecs = [key for key in engine.CONTAINERS if key.endswith("_nvenc")]
    # Independent one-frame probes. A busy driver can reject concurrent
    # sessions, so retry failures alone when another codec succeeded.
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="nvenc-probe") as probes:
        available = dict(zip(codecs, probes.map(check_nvenc, codecs)))
    if any(available.values()):
        for codec, ready in available.items():
            if not ready:
                available[codec] = check_nvenc(codec)
    return available


# Overlap the driver/model checks and isolated encoder probes with loading
# the API. Both checks must finish before we accept any requests or jobs.
ROOT = Path(__file__).parent.resolve()
with ThreadPoolExecutor(max_workers=2, thread_name_prefix="studio-startup") as startup:
    encoder_probe = startup.submit(probe_encoders)
    gpu_probe = startup.submit(GpuRuntime, ROOT)

    from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
    from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, Field, ConfigDict, model_validator
    from PIL import Image, ImageOps, UnidentifiedImageError
    import studio_storage
    import studio_cleanup
    from studio_cleanup import folder_bytes
    import studio_cache
    import studio_diagnostics
    import image_normalization
    import studio_previews
    import live_preview
    import studio_sequence
    import studio_vram
    import studio_layers
    import studio_stack_image
    from process_runner import ProcessGroup, RenderCancelled
    from runtime_identity import pending_ota_only
    from video_pipeline import EXPORT_PARTIAL_PREFIX, prefer_preview_nvdec, source_timeline_window, stream_supported

    GPU = gpu_probe.result()
    ENCODER_AVAILABLE = encoder_probe.result()

NVENC_AVAILABLE = ENCODER_AVAILABLE["h264_nvenc"]
WINDOWS_BUILD = engine.windows_build()
DEFAULT_CODEC = engine.default_video_codec(WINDOWS_BUILD, ENCODER_AVAILABLE)
UPLOADS, OUTPUTS = ROOT / "uploads", ROOT / "ui_out"
STATE_FILE = ROOT / "studio-state.json"
UPLOADS.mkdir(exist_ok=True)
OUTPUTS.mkdir(exist_ok=True)


@asynccontextmanager
async def lifespan(_api):
    shutdown_requested.clear()
    if storage_warning:
        yield
        shutdown_requested.set()
        return
    # Queued work is durable. A previously running video is deliberately paused
    # until the user resumes it, so a restart never silently starts a long export.
    with mutex:
        pending = [j for j in jobs.values() if j.get("status") == "queued" and j.get("queue_version") == 1]
        for job in sorted(pending, key=lambda j: (j.get("queued_at") or j.get("created_at") or 0)):
            submit_queued(job["id"])
        for asset in assets.values():
            if asset.get("preview_status") == "preparing":
                enqueue_source_preview(asset["id"])
    yield
    shutdown_requested.set()
    with mutex:
        for event in cancellation.values():
            event.set()
        for event in source_preview_cancellation.values():
            event.set()
        owned = list(runners.values()) + list(source_preview_runners.values()) + list(playback_runners.values())
        owned.extend(still_runners.values())
        owned.extend(sequence_runners.values())
    for group in owned:
        group.cancel()
    # The shell waits for the service to exit before closing the Windows job.
    # Queued callbacks can be dropped here: their records remain queued on disk.
    worker.shutdown(wait=True, cancel_futures=True)
    preview_worker.shutdown(wait=True, cancel_futures=True)
    sequence_worker.shutdown(wait=True)
    with mutex:
        if any(job.get("storage_warning") for job in jobs.values()):
            try:
                persist()
            except OSError:
                logging.exception("Could not flush task records before exit")


async def check_writable(request: Request):
    if request.method not in {"GET", "HEAD"} and request.url.path != "/api/cache/lookup":
        if storage_warning:
            raise HTTPException(503, storage_warning)
        if shutdown_requested.is_set():
            raise HTTPException(503, "任务服务正在退出，请重新打开程序。")


api = FastAPI(title="DLSS Studio", docs_url=None, redoc_url=None, lifespan=lifespan,
              dependencies=[Depends(check_writable)])
mutex = threading.RLock()
worker = ThreadPoolExecutor(max_workers=1)
preview_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="source-preview")
runners, cancellation = {}, {}
shutdown_requested = threading.Event()
uploading_ids = set()
cache_leases = set()
transition_pending = threading.Event()
source_preview_queued, source_preview_runners, source_preview_cancellation = set(), {}, {}
still_runners = {}
playback_runners = {}
result_previews = {}
preview_futures = {}
sequence_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="png-export")
sequences, sequence_runners, sequence_downloads = {}, {}, set()
ACTIVE = studio_storage.ACTIVE
RETAINED = studio_storage.RETAINED
assets, jobs, storage_warning = studio_storage.open_history(STATE_FILE, ROOT)


def persist():
    # Callers hold mutex. Only lifecycle transitions hit disk, never each frame.
    if storage_warning:
        raise OSError(storage_warning)
    studio_storage.save(STATE_FILE, ROOT, assets, jobs)


def commit_transition(job, **values):
    """A reversible user action is acknowledged only once durable."""
    before = job.copy()
    transition_pending.set()
    job.update(values)
    job.pop("storage_warning", None)
    try:
        persist()
    except OSError as exc:
        job.clear()
        job.update(before)
        raise HTTPException(507, "任务状态未能保存，本次更改未生效。请检查磁盘空间后重试。") from exc
    finally:
        transition_pending.clear()


def update_job(jid, save=False, **values):
    with mutex:
        job = jobs[jid]
        job.update(values)
        if save:
            job.pop("storage_warning", None)
            try:
                persist()
            except OSError:
                # A running process may already have stopped. Rolling this back
                # would claim the process was still running.
                job["storage_warning"] = (
                    "任务已暂停，但暂停记录未保存。请释放磁盘空间后再关闭工作台。"
                    if job.get("status") == "paused" else "任务记录暂时无法保存，请及时下载结果。")
                logging.exception("Could not persist job state")


def public_asset(item):
    return {key: value for key, value in item.items() if key != "path" and not key.endswith("_path")}


def update_asset(aid, save=False, **values):
    with mutex:
        if aid not in assets:
            return
        assets[aid].update(values)
        if save:
            try:
                persist()
            except OSError:
                assets[aid]["storage_warning"] = "显示预览记录暂时无法保存，原片仍保留。"


def video_metadata(info):
    return dict(duration=info.get("duration", 0), fps=info["fps"],
                transfer=info.get("trc", "unknown"), color_primaries=info.get("primaries", "unknown"),
                variable_frame_rate=info.get("vfr", False), video_codec=info.get("video_codec"),
                frame_count=info.get("frames", 0), pixel_format=info.get("pix_fmt"),
                audio_codecs=[stream.get("codec_name", "") for stream in info.get("audio_streams", [])],
                sample_aspect_ratio=info.get("sample_aspect_ratio"),
                display_aspect_ratio=info.get("display_aspect_ratio"))


def source_preview_needed(info, suffix):
    if info.get("trc") in {"smpte2084", "arib-std-b67"}:
        return True
    codec = info.get("video_codec")
    if not codec:
        return False
    playable = (suffix in {".mp4", ".m4v"} and codec in {"h264", "av1"}) or \
               (suffix == ".webm" and codec in {"vp8", "vp9", "av1"})
    if not playable or codec == "h264" and (info.get("bits") or 0) > 8:
        return True
    # bits_per_raw_sample is often absent, even on high-bit-depth files.
    # Keep full-size 4:2:0 playback. Nonstandard chroma and depth profiles
    # are not reliably decoded by the Windows browser video path.
    pixel = info.get("pix_fmt")
    if not pixel or pixel in {"unknown", "yuv420p", "yuvj420p", "nv12"}:
        return False
    return not (codec in {"av1", "vp9"} and pixel in {"yuv420p10le", "yuv420p10be", "p010le"})


def enqueue_source_preview(aid):
    with mutex:
        if aid in source_preview_queued or aid not in assets or shutdown_requested.is_set():
            return
        source_preview_queued.add(aid)
        source_preview_cancellation[aid] = threading.Event()
        try:
            preview_worker.submit(prepare_source_preview, aid)
        except RuntimeError:
            source_preview_queued.discard(aid)
            source_preview_cancellation.pop(aid, None)
            update_asset(aid, save=True, preview_status="failed", preview_url=None,
                         preview_message="显示预览服务已停止，重开工作台后可重试。")


def prepare_source_preview(aid):
    group = None
    try:
        with mutex:
            item = assets.get(aid)
            if not item or shutdown_requested.is_set():
                return
            item = dict(item)
            event = source_preview_cancellation.setdefault(aid, threading.Event())
        group = ProcessGroup(event, priority=0x4000 if os.name == "nt" else 0)
        with mutex:
            source_preview_runners[aid] = group
        update_asset(aid, save=True, preview_status="preparing", preview_progress=0,
                     preview_message="正在准备原片显示预览，仍可开始增强。")
        def progress(value):
            update_asset(aid, preview_progress=value.get("progress", 0),
                         preview_message="正在准备原片显示预览，仍可开始增强。")
        values = studio_previews.build(item, UPLOADS, group, NVENC_AVAILABLE, progress)
        group.check()
        update_asset(aid, save=True, **values)
    except RenderCancelled:
        if shutdown_requested.is_set():
            update_asset(aid, save=True, preview_status="preparing", preview_url=None,
                         preview_message="显示预览准备已暂停，重开后会继续。")
        else:
            update_asset(aid, save=True, preview_status="failed", preview_url=None,
                         preview_message="显示预览准备已取消，可以重试；原片仍保留。")
    except Exception as exc:
        update_asset(aid, save=True, preview_status="failed", preview_url=None,
                     preview_message="显示预览准备失败，原片仍可增强；可以重试。 " + str(exc)[-300:])
    finally:
        if group:
            group.close()
        with mutex:
            source_preview_queued.discard(aid)
            source_preview_runners.pop(aid, None)
            source_preview_cancellation.pop(aid, None)


def queue_positions():
    queued = sorted((j for j in jobs.values() if j.get("status") == "queued"),
                    key=lambda j: (j.get("queued_at") or j.get("created_at") or 0))
    return {job["id"]: index for index, job in enumerate(queued, 1)}


def public_job(job, positions=None, *, progress_only=False, coverage=True):
    # A list must never expand every checkpoint or ship every render log.
    summary = positions is not None
    omitted = {"log", "runtime", "coverage", "metrics"} if summary or progress_only else set()
    omitted.add("layer_sha256")
    if progress_only:
        omitted.add("settings")
    result = {key: value for key, value in job.items() if not key.endswith("_path") and key not in omitted}
    if job.get("status") == "done" and job.get("layer_sha256"):
        base = f"/api/jobs/{job['id']}/layers/"
        if "0" in job["layer_sha256"]:
            result["resized_preview"] = base + "0"
        result["layer_previews"] = [base + str(i) for i in range(1, 5) if str(i) in job["layer_sha256"]]
    if not summary and job["id"] in result_previews:
        result["preview_build"] = result_previews[job["id"]].copy()
    for key, aid in (("asset", job.get("asset_id")), ("source_asset", job.get("source_asset_id"))):
        if aid in assets:
            result[key] = public_asset(assets[aid])
    result["queue_position"] = 0
    if job.get("status") == "queued":
        result["queue_position"] = (positions if summary else queue_positions()).get(job["id"], 0)
    result["resumable"] = bool(not storage_warning and job.get("phase") != "environment_changed" and
                               (job.get("status") == "paused" or job.get("resume_supported") and
                                job.get("status") in {"error", "cancelled"}))
    if coverage and not summary and not progress_only:
        attach_coverage(result)
    return result


def attach_coverage(result):
    if result.get("resume_supported"):
        try:
            result["coverage"] = studio_cache.checkpoint_coverage(studio_cache.owned_path(OUTPUTS, result["id"] + "/work"))["ranges"]
        except ValueError:
            result.update(coverage=[], resumable=False)


@api.get("/api/health")
async def health_endpoint():
    return health()


def health():
    # Copy just the registry before inspecting states. Disk I/O, component
    # checks and slow history readers must not delay the desktop close guard.
    states = [j.get("status") for j in jobs.copy().values()]
    return {"app": "dlss-studio", "instance": hashlib.sha256(str(ROOT).lower().encode()).hexdigest(),
            "busy": (transition_pending.is_set() or any(status in ACTIVE for status in states)
                     or bool(uploading_ids or source_preview_queued or still_runners or result_previews or sequence_runners or sequence_downloads)),
            "queued": states.count("queued"), "paused": states.count("paused"),
            "storage_warning": storage_warning}


OutputSize = Literal["原始尺寸（不放大）", "720p (1280×720)", "1080p (1920×1080)", "1440p (2560×1440)", "4K (3840×2160)"]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, validate_default=True)
    asset_id: str
    request_id: str | None = Field(None, max_length=64)
    job_kind: Literal["full", "frame", "clip"] = "full"
    clip_start: float = Field(0, ge=0)
    clip_duration: float = Field(3, gt=0)
    source_asset_id: str | None = None
    frame_time: float | None = Field(None, ge=0)
    size: OutputSize = "原始尺寸（不放大）"
    style: str = "默认"
    preset: str = "默认"
    layers: list[studio_layers.Layer] = Field(default_factory=list, max_length=5)
    layer_previews: bool = False
    intensity: float = Field(1, ge=0, le=2)
    local_structure: float = Field(1, ge=0, le=2)
    local_tone: float = Field(1, ge=0, le=2)
    skin: float = Field(1, ge=0, le=2)
    global_tone: float = Field(1, ge=0, le=2)
    detail: float = Field(1, ge=0, le=2)
    color: float = Field(1, ge=0, le=1)
    ui_correction: bool = False
    auto_mask: bool = False
    hdr: bool = False
    stability: float = Field(0, ge=0, le=1)
    protect_region: list[float] = Field(default_factory=list, max_length=4)
    protect_skin: float = Field(0, ge=0, le=1)
    protect_highlights: float = Field(0, ge=0, le=1)
    render_scale: float = Field(1, ge=.5, le=1)
    edge_aware: bool = False
    protect_subtitles: bool = False
    motion: bool = True
    motion_vis: bool = False
    motion_engine: str = "auto"
    codec: str = DEFAULT_CODEC
    container: str = "mp4"
    cq: int = Field(19, ge=0, le=51)
    bitrate: int = Field(0, ge=0, le=1000000)
    bitrate_mode: Literal["auto", "manual"] = "auto"
    bit_depth: int = 8 if DEFAULT_CODEC.startswith("h264_") else 10
    enc_preset: str = "p5"
    audio: str = "auto"
    prores_profile: str = "hq"
    frames: int = Field(0, ge=0)
    checkpoint_mode: Literal["auto", "append", "stream", "lossless"] = "auto"
    segment_seconds: float = Field(10, ge=1, le=60)
    warmup_frames: int = Field(16, ge=0, le=120)
    preserve_media: bool = True
    timing_mode: Literal["preserve", "cfr"] = "preserve"
    frame_interpolation: bool = False
    diagnostic: bool = False

    @model_validator(mode="before")
    @classmethod
    def preserve_explicit_bitrate(cls, values):
        # Earlier saved versions and API clients have no bitrate_mode field.
        if isinstance(values, dict) and "bitrate" in values and "bitrate_mode" not in values:
            values = {**values, "bitrate_mode": "manual"}
        return values

    @model_validator(mode="after")
    def reflect_first_layer(self):
        # Keep legacy summaries and command-line defaults consistent with the chain.
        if self.layers:
            first = self.layers[0].model_dump()
            self.style = ("默认", "自然", "电影")[first.pop("style")]
            self.preset = f"预设 {first.pop('preset')}"
            for name, value in first.items():
                if name in type(self).model_fields:
                    setattr(self, name, value)
        return self


def continuous_nr(metrics):
    # One frame can contribute up to five model evaluations in a chain.
    layers = metrics.get("nr_layers") or [metrics]
    return int(metrics.get("frames", 0)) >= 2 and any(
        int(row.get("nr_evaluated_frames") or 0) >= 2 for row in layers)


def validate_settings(s):
    if s.layer_previews and (s.job_kind != "full" or len(s.layers) < 2):
        raise HTTPException(400, "逐层对比需要 2 至 5 层的图片配方。")
    if s.layers and s.motion_vis:
        raise HTTPException(400, "使用串联配方时请关闭光流可视化。")
    if s.protect_region:
        if len(s.protect_region) != 4 or any(not 0 <= v <= 1 for v in s.protect_region):
            raise HTTPException(400, "保护区域需要归一化的 x、y、宽度和高度。")
        x, y, width, height = s.protect_region
        if width <= 0 or height <= 0 or x + width > 1.000001 or y + height > 1.000001:
            raise HTTPException(400, "保护区域超出画面范围。")
    for value, allowed in [(s.size, engine.SIZES), (s.style, engine.STYLES),
                           (s.preset, engine.PRESETS),
                           (s.codec, engine.CONTAINERS), (s.motion_engine, nr_video.MOTION_ENGINES),
                           (s.audio, engine.AUDIO), (s.prores_profile, engine.PRORES_PROFILES),
                           (s.enc_preset, [f"p{i}" for i in range(1, 8)]), (s.bit_depth, [8, 10])]:
        if value not in allowed:
            raise HTTPException(400, "参数无效，请重新选择设置。")
    if s.container not in engine.CONTAINERS[s.codec]:
        raise HTTPException(400, "所选编码与文件格式不兼容。")


def model_args(s, for_video=False, selection=None):
    args = engine.nr_model_args(s.style, s.preset, s.intensity, s.local_structure, s.local_tone,
        s.skin, s.global_tone, s.detail, s.color, s.ui_correction, s.auto_mask, s.hdr if not for_video else False)
    # The reviewed runtime selects the lighter B network for "Default" without
    # adding a UI control. Explicit legacy/API presets remain explicit.
    if engine.PRESETS[s.preset] == 0 and getattr(selection, "nr_preset", 0):
        args[args.index("--nr-preset") + 1] = str(selection.nr_preset)
    args += ["--nr-stability", str(s.stability), "--nr-protect-skin", str(s.protect_skin),
             "--nr-protect-highlights", str(s.protect_highlights), "--nr-render-scale", str(s.render_scale)]
    if s.edge_aware and s.render_scale < 1:
        args += ["--nr-edge-aware", "1"]
    if for_video and s.protect_subtitles:
        args += ["--nr-protect-subtitles", "1"]
    if s.protect_region:
        args += ["--nr-protect", ",".join(str(value) for value in s.protect_region)]
    return args


def build_command(s, item, folder, selection, render_key=None, stage_key=None):
    sr = selection.args()
    if item["kind"] == "image":
        cache = [] if s.layers else ["--nr-cache-dir", str(folder / "nr-cache")]
        return ([engine.EXE, "--nr-run", "--in", item["path"], "--out", str(folder)]
                + cache + sr + model_args(s, selection=selection)
                + engine.size_args_image(item["path"], s.size, 0, 0, 1)
                + studio_stack_image.layer_args(s.layers)
                + (["--nr-layer-previews"] if s.layer_previews else []))
    out = folder / ("result." + s.container)
    bitrate = engine.recommended_bitrate(s.size, item["width"], item["height"]) if s.bitrate_mode == "auto" else s.bitrate
    args = [os.sys.executable, engine.NRV, "--in", item["path"], "--out", str(out),
            "--nr-motion-engine", s.motion_engine, "--nr-motion", "1" if s.motion else "0",
            "--codec", s.codec, "--enc-preset", s.enc_preset, "--bit-depth", str(s.bit_depth),
            "--prores-profile", s.prores_profile, "--audio", s.audio, "--cq", str(s.cq),
            "--bitrate", str(bitrate)] + sr + model_args(s, for_video=True, selection=selection) + engine.size_args_video(s.size, 0, 0, 1)
    if s.layers:
        args += ["--nr-layers", json.dumps([layer.model_dump() for layer in s.layers], separators=(",", ":"))]
    if getattr(selection, "profile", None) in ("rtx30", "rtx40", "rtx50"):
        args += ["--nvidia-profile", selection.profile, "--gpu-luid", selection.luid]
    if s.frame_interpolation:
        args.append("--frame-interpolation")
    if s.motion_vis:
        args.append("--nr-motion-vis")
    if s.frames:
        args += ["--frames", str(s.frames)]
    if s.job_kind == "clip":
        args += ["--start", str(s.clip_start), "--duration", str(s.clip_duration)]
    args += ["--work-dir", str(folder / "work"), "--resume", "--pause-file", str(folder / "pause.request"),
             "--checkpoint-mode", s.checkpoint_mode, "--segment-seconds", str(s.segment_seconds), "--warmup-frames", str(s.warmup_frames),
             "--preserve-media", "1" if s.preserve_media else "0", "--timing", s.timing_mode]
    if render_key:
        args += ["--render-key", render_key]
    if stage_key:
        args += ["--nr-cache-key", stage_key]
    return args


@api.get("/api/options")
def options():
    hardware = GPU.public()
    return {"sizes": list(get_args(OutputSize)), "layer_recipes": studio_layers.recipes(), "hardware": hardware,
            "image_recipes": studio_layers.image_recipes(),
            "storage_warning": storage_warning, "audio_by_container": nr_video.AUDIO_BY_CONTAINER,
            "copyable_audio": {key[1:]: sorted(value) if value is not None else None
                               for key, value in nr_video.COPYABLE_AUDIO.items()},
            "nvidia_video": nvidia_video.capabilities(hardware.get("profile")),
            "codecs": engine.CODECS, "containers": engine.CONTAINERS,
            "nvenc_available": NVENC_AVAILABLE, "encoder_available": ENCODER_AVAILABLE,
            "video_defaults": {"codec": DEFAULT_CODEC, "container": "mp4", "bitrate_mode": "auto",
                "windows_build": WINDOWS_BUILD,
                "bitrates": {size: engine.recommended_bitrate(size) for size in get_args(OutputSize)}}, "version": 2}


def remove_folder(path, parent):
    # Only direct, generated child directories are eligible; never follow a junction.
    path, parent = Path(path), Path(parent).resolve()
    resolved = path.resolve()
    if resolved.parent != parent or path.is_symlink() or (path.lstat().st_file_attributes & 0x400 if os.name == "nt" else False):
        raise ValueError("拒绝清理缓存目录之外的文件。")
    shutil.rmtree(path)


@api.post("/api/upload")
def upload(file: UploadFile = File(...)):
    # A sync route runs in FastAPI's thread pool. Copying, PIL and ffprobe must not
    # block the event loop serving status, cancellation and video range requests.
    name = Path(file.filename or "素材").name
    suffix = Path(name).suffix.lower()
    image_ext = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
    video_ext = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
    aid = uuid.uuid4().hex
    folder = UPLOADS / aid
    try:
        if suffix not in image_ext | video_ext:
            raise HTTPException(400, "暂不支持此格式，请上传常见图片或视频文件。")
        with mutex:
            uploading_ids.add(aid)
            folder.mkdir()
        path = folder / ("source" + suffix)
        # Videos are stored verbatim. Compute their identity in the copy
        # pass instead of reading the completed file back from disk.
        video_hash = hashlib.sha256() if suffix in video_ext else None
        with path.open("wb") as target:
            if video_hash is None:
                shutil.copyfileobj(file.file, target, 1024 * 1024)
            else:
                for block in iter(lambda: file.file.read(1024 * 1024), b""):
                    target.write(block)
                    video_hash.update(block)
        if video_hash is not None:
            written = path.stat()
        image_metadata = {}
        if suffix in image_ext:
            normalized = folder / "normalized.png"
            image_metadata = image_normalization.normalize(path, normalized, engine.find_tool("ffmpeg"))
            w, h = image_metadata["width"], image_metadata["height"]
            target = folder / "source.png"
            normalized.replace(target)
            if path != target:
                path.unlink()
            path, kind = target, "image"
        else:
            info = nr_video.probe(engine.find_tool("ffprobe"), str(path))
            w, h, kind = info["w"], info["h"], "video"
        item = {"id": aid, "name": name, "kind": kind, "width": w, "height": h,
                "bytes": path.stat().st_size, "path": str(path), "url": f"/api/assets/{aid}",
                "created_at": time.time()}
        item.update(image_metadata)
        if kind == "video":
            item.update(video_metadata(info), source_sha256=video_hash.hexdigest(),
                        fingerprint_stat=[written.st_size, written.st_mtime_ns],
                        preview_status="preparing" if source_preview_needed(info, suffix) else "not_needed",
                        preview_url=None)
        studio_cache.source_fingerprint(item)
        with mutex:
            assets[aid] = item
            try:
                persist()
            except Exception:
                assets.pop(aid, None)
                raise
            if item.get("preview_status") == "preparing":
                enqueue_source_preview(aid)
            return public_asset(item)
    except HTTPException:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise HTTPException(400, "图片无法读取或尺寸过大，请检查文件或缩小尺寸后上传。") from exc
    except OSError as exc:
        raise HTTPException(507, "素材无法保存，请检查磁盘空间和文件夹写入权限。") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc) or "无法读取这个文件，请检查文件是否完整。") from exc
    except (KeyError, IndexError, subprocess.SubprocessError) as exc:
        raise HTTPException(400, "无法读取这个文件，请检查文件是否完整或先转换格式。") from exc
    finally:
        file.file.close()
        with mutex:
            uploading_ids.discard(aid)
            if aid not in assets and folder.exists():
                try:
                    remove_folder(folder, UPLOADS)
                except OSError:
                    logging.exception("Could not remove failed upload")


@api.get("/api/assets/{aid}/info")
def asset_info(aid: str):
    with mutex:
        if aid not in assets:
            raise HTTPException(404, "素材已失效，请重新上传。")
        item = assets[aid]
        # A proxy can disappear while Studio stays open. A ready URL that
        # now returns 404 leaves the player without a retry button.
        proxy = item.get("source_preview_path")
        if (not storage_warning and item.get("preview_status") == "ready"
                and proxy and not Path(proxy).is_file()):
            item.pop("source_preview_path", None)
            update_asset(aid, save=True, preview_status="preparing", preview_url=None, preview_progress=0)
            enqueue_source_preview(aid)
        legacy_video = item["kind"] == "video" and (not {
            "preview_status", "audio_codecs", "variable_frame_rate", "sample_aspect_ratio", "display_aspect_ratio"
        }.issubset(item) or item.get("preview_status") == "not_needed" and "pixel_format" not in item)
        path = item["path"]
    if legacy_video and not storage_warning:
        try:
            info = nr_video.probe(engine.find_tool("ffprobe"), path)
            values = video_metadata(info)
            with mutex:
                if item.get("preview_status") in {None, "not_needed"}:
                    needed = source_preview_needed(info, Path(path).suffix.lower())
                    values.update(preview_status="preparing" if needed else "not_needed", preview_url=None)
                update_asset(aid, save=True, **values)
                if values.get("preview_status") == "preparing":
                    enqueue_source_preview(aid)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError, IndexError):
            with mutex:
                if "preview_status" not in item:
                    update_asset(aid, save=True, preview_status="failed", preview_url=None,
                                 preview_message="无法检查原片显示格式，可重试准备显示预览。")
    with mutex:
        if aid not in assets:
            raise HTTPException(404, "素材已失效，请重新上传。")
        return public_asset(assets[aid])


@api.get("/api/assets/{aid}/still")
def source_still(aid: str, at: float = 0):
    """Serve at most one in-memory positioning frame across all workspaces."""
    if not math.isfinite(at) or at < 0:
        raise HTTPException(400, "请输入有效的时间。")
    headers = {"Cache-Control": "no-store"}
    with mutex:
        item = assets.get(aid)
        if not item or item.get("kind") != "video":
            raise HTTPException(404, "视频素材已失效。")
        if still_runners or shutdown_requested.is_set() or item.get("preview_status") != "preparing":
            return Response(status_code=204, headers=headers)
        try:
            path = Path(item["path"])
            if studio_cache.owned_path(UPLOADS, aid + "/" + path.name) != path or not path.is_file():
                raise ValueError
        except ValueError as exc:
            raise HTTPException(404, "视频素材已失效。") from exc
        group = ProcessGroup(threading.Event())
        still_runners[aid] = group
    try:
        data = studio_previews.source_still(path, at, group)
        if data:
            return Response(data, media_type="image/png", headers=headers)
    except (OSError, RenderCancelled, subprocess.SubprocessError, ValueError, RuntimeError):
        # An optional seek snapshot must never interrupt the full proxy or render.
        logging.debug("Source positioning frame unavailable", exc_info=True)
    finally:
        try:
            group.close()
        finally:
            with mutex:
                still_runners.pop(aid, None)
    return Response(status_code=204, headers=headers)


class MediaResponse(FileResponse):
    """Keep FileResponse's range handling but stop reading when the viewer seeks away."""

    chunk_size = 512 * 1024

    async def __call__(self, scope, receive, send):
        # The local server can silently discard writes after a disconnect.
        # Waiting for a failed send would read the rest of a multi-GB movie.
        sending = False

        async def watch_client():
            while (await receive())["type"] != "http.disconnect":
                pass
            # Never cancel an open/read/close in the file worker. Interrupt
            # a blocked socket write, or stop at the next send boundary.
            if sending:
                transfer.cancel()

        async def write(message):
            nonlocal sending
            if watcher.done():
                raise asyncio.CancelledError
            sending = True
            try:
                await send(message)
            finally:
                sending = False

        watcher = asyncio.create_task(watch_client())
        transfer = asyncio.create_task(super().__call__(scope, receive, write))
        try:
            await transfer
        except asyncio.CancelledError:
            if not watcher.done():
                raise
            watcher.result()
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


@api.get("/api/assets/{aid}/preview")
def source_preview_file(aid: str):
    with mutex:
        item = assets.get(aid)
        if not item or item.get("preview_status") != "ready":
            raise HTTPException(404, "原片显示预览尚未准备好。")
        try:
            path = studio_cache.owned_path(UPLOADS, aid + "/source_preview.mp4")
        except ValueError as exc:
            raise HTTPException(404, "原片显示预览已失效。") from exc
        if not path.is_file():
            raise HTTPException(404, "原片显示预览已失效。")
        return MediaResponse(path, media_type="video/mp4")


@api.post("/api/assets/{aid}/preview")
def retry_source_preview(aid: str):
    with mutex:
        item = assets.get(aid)
        if not item or item.get("kind") != "video" or not Path(item["path"]).is_file():
            raise HTTPException(404, "视频素材已失效，请重新上传。")
        if aid not in source_preview_queued:
            update_asset(aid, save=True, preview_status="preparing", preview_url=None, preview_progress=0,
                         preview_message="已加入原片显示预览准备队列。")
            enqueue_source_preview(aid)
        return public_asset(item)


@api.get("/api/assets/{aid}")
def asset_file(aid: str):
    with mutex:
        item = assets.get(aid)
        if not item or not Path(item["path"]).is_file():
            raise HTTPException(404, "素材已失效，请重新上传。")
        return MediaResponse(item["path"])


def progress_values(line):
    if line.startswith("NRINFO "):
        try:
            value = json.loads(line[7:])
            if value.get("phase") == "disk_estimate":
                return {"disk_warning": str(value.get("message", ""))[:160]}
            if value.get("phase") in {"source_hash", "checkpoint_hash"}:
                done, total = max(0, int(value.get("bytes") or 0)), max(0, int(value.get("total_bytes") or 0))
                amount = f"{done / 1048576:.1f} / {total / 1048576:.1f} MiB" if total else f"{done / 1048576:.1f} MiB"
                if value["phase"] == "checkpoint_hash":
                    # Keep render progress while verifying individual checkpoint files.
                    return {"phase": "analyzing", "message": "正在校验增强片段 · " + amount,
                            "checkpoint_bytes_checked": done, "checkpoint_total_bytes": total, "eta": None}
                return {"phase": "analyzing", "progress": None, "message": "正在校验源视频 · " + amount,
                        "source_bytes_checked": done, "source_total_bytes": total, "eta": None}
            if value.get("phase") == "timeline_scan":
                frames = max(0, int(value.get("frames_scanned") or 0))
                return {"phase": "analyzing", "progress": None,
                        "message": f"正在读取源帧时间戳 · 已扫描 {frames} 帧", "source_frames_scanned": frames, "eta": None}
        except (ValueError, TypeError, OverflowError):
            return {}
    if line.startswith("NRJOB "):
        try:
            value = json.loads(line[6:])
            frame, total = int(value.get("frame", 0)), int(value.get("total_frames", 0))
            phase = value.get("phase")
            return {"phase": phase if phase in ("encoding", "interpolation") else "render",
                    "message": str(value.get("message") or "正在增强视频")[:160],
                    "frame": max(0, frame), "total_frames": max(0, total),
                    "progress": max(0, min(99, int(value.get("progress", frame * 100 / total if total else 0)))),
                    "fps": max(0, float(value.get("fps", 0))), "eta": str(value.get("eta") or "--:--")[:24]}
        except (ValueError, TypeError, OverflowError):
            return {}
    match = re.search(r"(\d+)\s*/\s*(\d+)\s*\(\s*(\d+)%\)\s*([\d.]+) fps\s+ETA ([\d:]+|--:--)", line)
    if match:
        frame, total, percent, fps, eta = match.groups()
        return dict(phase="render", message="正在增强视频", progress=min(99, int(percent)),
                    frame=int(frame), total_frames=int(total), fps=float(fps), eta=eta)
    return {}


def runtime_identity(selection, wait_for_models=False):
    identity = getattr(GPU, "identity", None)
    if callable(identity):
        value = identity(selection)
        # Retry in the worker so a driver's config rewrite never blocks the HTTP request.
        deadline = time.monotonic() + (6 if wait_for_models else 0)
        while not value.get("model", {}).get("stable", True) and time.monotonic() < deadline:
            time.sleep(.25)
            value = identity(selection)
        return value
    # Transitional or older runtime adapters still get a conservative identity.
    return {"schema": 1, "gpu": {"luid": selection.luid, "profile": selection.profile},
            "runtime": {"sha256": selection.sha256}, "pipeline": studio_cache.CACHE_SCHEMA,
            "renderer": studio_cache.digest_file(engine.EXE) if Path(engine.EXE).is_file() else "missing"}


def submit_queued(jid):
    """Caller owns mutex; the executor is serial and each durable job is checked again."""
    cancellation[jid] = threading.Event()
    try:
        worker.submit(run_queued, jid, cancellation[jid])
    except RuntimeError as exc:
        cancellation.pop(jid, None)
        update_job(jid, save=True, status="error", phase="error", message="任务服务已停止，请重新打开程序。")
        raise HTTPException(503, "任务服务已停止，请重新打开程序。") from exc


def run_queued(jid, ticket=None):
    # A resumed job gets a fresh ticket and moves to the back. Never let an
    # abandoned executor slot consume a newer submission with the same job ID.
    with mutex:
        if ticket is None:
            ticket = cancellation.get(jid)
        if ticket is not cancellation.get(jid):
            return
        job = jobs.get(jid)
        if not job or job.get("status") != "queued" or shutdown_requested.is_set():
            return
        item = assets.get(job.get("asset_id"))
        if not item or not Path(item["path"]).is_file():
            update_job(jid, save=True, status="error", phase="missing", message="源素材已失效，无法继续任务。")
            return
        item = dict(item)
    try:
        settings = Settings(**job["settings"])
        selection = GPU.prepare()
        work = studio_cache.owned_path(OUTPUTS, jid + "/work")
        coverage = studio_cache.checkpoint_coverage(work) if item["kind"] == "video" else {"ranges": []}
        complete = bool(coverage["ranges"] and sum(span["frames"] for span in coverage["ranges"]) == coverage["total_frames"])
        identity = runtime_identity(selection, wait_for_models=bool(coverage["ranges"] and not complete))
        with mutex:
            if (ticket is not cancellation.get(jid) or jobs.get(jid, {}).get("status") != "queued"
                    or shutdown_requested.is_set()):
                return
            old_runtime = jobs[jid].get("runtime", {})
            old_key = jobs[jid].get("nr_key")
            checkpoint = work / "checkpoint.json"
            post_only = bool(complete and old_key and coverage["render_key"] == old_key and
                             pending_ota_only(old_runtime, identity))
            if post_only:
                # These stages read only verified, already enhanced pixels. Do
                # not let a missing or damaged checkpoint start an NR render.
                identity = old_runtime
            elif checkpoint.exists() and not identity.get("cacheable", True):
                changing = not identity.get("model", {}).get("stable", True)
                cancellation.pop(jid, None)
                update_job(jid, save=True, status="paused", phase="runtime_unstable",
                           message=("NVIDIA 模型配置正在更新或暂时无法读取；状态稳定后可继续。" if changing else
                                    "运行库或驱动暂时无法校验；恢复后可继续。"), resumable=True)
                return
            key, nr_key = studio_cache.render_keys(settings, item, identity)
            if old_key and old_key != nr_key and checkpoint.exists() and old_runtime.get("cacheable", True):
                cancellation.pop(jid, None)
                update_job(jid, save=True, status="paused", phase="environment_changed",
                           message="运行库、驱动、模型或素材已变化；请创建新任务，旧片段仍保留。", resumable=False)
                return
            jobs[jid].update(runtime=identity, cache_key=key, nr_key=nr_key)
            jobs[jid]["coverage_key"] = studio_cache.processing_key(settings, item, identity)
            jobs[jid]["stage_key"] = studio_cache.model_stage_key(settings, item, identity)
            commit_transition(jobs[jid], status="running", phase="initializing", message="正在准备处理…")
        if post_only:
            render(jid, settings, item, selection, post_only=True)
        else:
            render(jid, settings, item, selection)
    except Exception as exc:
        with mutex:
            if ticket is cancellation.get(jid) and jobs.get(jid, {}).get("status") in {"queued", "running"}:
                cancellation.pop(jid, None)
                update_job(jid, save=True, status="error", phase="error", message=str(exc), finished_at=time.time())


def completed_match(key, exclude=None, check=None):
    matches = (j for j in jobs.copy().values() if j["id"] != exclude and j.get("status") == "done"
               and j.get("cache_key") == key and j.get("runtime", {}).get("cacheable", True)
               and j.get("cache_safe", True))
    for candidate in sorted(matches, key=lambda j: j.get("finished_at") or 0, reverse=True):
        output = candidate.get("output_profile", {})
        if not (output.get("requested_codec") or output.get("interpolation_note")) and \
                studio_cache.valid_result(candidate, check=check):
            return candidate
    return None


def image_stage_match(nr_key, exclude=None, check=None):
    matches = (j for j in jobs.copy().values() if j["id"] != exclude and j.get("status") == "done"
               and j.get("nr_key") == nr_key and j.get("stage_path")
               and j.get("cache_safe", True) and j.get("runtime", {}).get("cacheable", True))
    for candidate in sorted(matches, key=lambda j: j.get("finished_at") or 0, reverse=True):
        stage = Path(candidate.get("stage_path") or "")
        try:
            if stage.is_file() and studio_cache.regular(stage) and stage.stat().st_size <= 256 * 1024 * 1024 \
                    and studio_cache.digest_file(stage, check=check) == candidate.get("stage_sha256"):
                return candidate
        except OSError:
            continue
    return None


def trim_stage_cache():
    """Intermediate cache is expendable. Finished result files never are."""
    with mutex:
        candidates = [(j, j["stage_path"]) for j in jobs.values() if j.get("stage_path")]
    stages = []
    for job, name in candidates:
        try:
            path = Path(name)
            stages.append((job, path, path.stat().st_size))
        except OSError:
            continue
    total = sum(entry[2] for entry in stages)
    for job, path, size in sorted(stages, key=lambda entry: (bool(entry[0].get("favorite")), (entry[0].get("finished_at") or 0))):
        if total <= 1024 * 1024 * 1024:
            break
        with mutex:
            if jobs.get(job["id"]) is not job or job.get("status") in RETAINED or job["id"] in cache_leases:
                continue
            try:
                owned = studio_cache.owned_path(OUTPUTS, job["id"] + "/nr-cache/" + path.name)
                if path != owned or path.suffix != ".nrstage" or job.get("stage_path") != str(path):
                    continue
                path.unlink()
                job.pop("stage_path", None)
                job.pop("stage_sha256", None)
                total -= size
            except (OSError, ValueError):
                pass


def trim_video_model_cache():
    # Raw predictions are optional acceleration, separate from the committed
    # lossless segments required to resume a long export.
    entries = []
    with mutex:
        candidates = [j for j in jobs.values() if j.get("status") not in ACTIVE
                      and j["id"] not in cache_leases and (j.get("work_path") or j.get("resume_supported"))]
    for job in candidates:
        try:
            # Most history entries have no model cache. Only descend through
            # individually checked, non-reparse ancestors, including "work".
            root = OUTPUTS / job["id"] / "work" / "nr"
            if not root.is_dir():
                continue
            root = studio_cache.owned_path(OUTPUTS, job["id"] + "/work/nr")
            for folder in root.iterdir():
                if folder.is_dir() and studio_cache.regular(folder):
                    entries.append((job, folder, folder_bytes(folder)))
        except (OSError, ValueError):
            continue
    total = sum(value[2] for value in entries)
    for job, folder, size in sorted(entries, key=lambda value: (bool(value[0].get("favorite")), (value[0].get("created_at") or 0))):
        if total <= 2 * 1024 * 1024 * 1024:
            break
        jid = job["id"]
        with mutex:
            if jobs.get(jid) is not job or job.get("status") in ACTIVE or jid in cache_leases:
                continue
            cache_leases.add(jid)
        try:
            expected = studio_cache.owned_path(OUTPUTS, jid + "/work/nr")
            if folder.parent == expected and studio_cache.regular(folder) and folder.resolve().parent == expected:
                shutil.rmtree(folder)
                total -= size
        except (OSError, ValueError):
            pass
        finally:
            with mutex:
                cache_leases.discard(jid)


def clean_export_partials(jid, container):
    # Only remove files generated in this job's private folder.
    try:
        folder = studio_cache.owned_path(OUTPUTS, jid)
        for path in folder.glob(f"{EXPORT_PARTIAL_PREFIX}*.{container}"):
            if re.fullmatch(r"[0-9a-f]{32}", path.stem.removeprefix(EXPORT_PARTIAL_PREFIX)):
                try:
                    studio_cache.owned_path(OUTPUTS, f"{jid}/{path.name}").unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
    except (OSError, ValueError):
        pass


def discard_layer_previews(jid):
    """A cancelled or failed still has no history viewer for partial snapshots."""
    try:
        folder = studio_cache.owned_path(OUTPUTS, jid)
        for path in folder.glob("*_nr.layer-[0-4].png"):
            try:
                studio_cache.owned_path(OUTPUTS, Path(jid) / path.name).unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
    except (OSError, ValueError):
        pass


def video_stage_candidates(stage_key, settings, item, exclude=None):
    full_duration = item.get("duration") or float("inf")
    duration = settings.clip_duration if settings.job_kind == "clip" else full_duration
    for job in jobs.copy().values():
        if job["id"] == exclude or job.get("stage_key") != stage_key or not job.get("cache_safe", True):
            continue
        previous = job.get("settings", {})
        limit = previous.get("frames", 0)
        if limit and (not settings.frames or limit < settings.frames):
            continue
        coverage = previous.get("clip_duration", 0) if previous.get("job_kind") == "clip" else full_duration
        if coverage >= duration and any((OUTPUTS / job["id"] / "work" / "nr").glob("segment-*/model.nrvc")):
            yield job


def render(jid, s, item, selection, post_only=False):
    with mutex:
        if jobs[jid].get("status") in {"paused", "done", "cancelled"}:
            return
        if jobs[jid].get("status") == "queued":
            update_job(jid, save=True, status="running", phase="initializing", message="正在准备处理…")
    group = None
    event = cancellation.setdefault(jid, threading.Event())
    started = time.monotonic()
    folder = OUTPUTS / jid
    try:
        folder = studio_cache.owned_path(OUTPUTS, jid)
        studio_cache.owned_path(OUTPUTS, jid + "/work")
        studio_cache.owned_path(OUTPUTS, jid + "/nr-cache")
        if event.is_set():
            raise RenderCancelled()
        folder.mkdir(exist_ok=True)
        if item["kind"] == "video":
            clean_export_partials(jid, s.container)
        identity = jobs[jid].get("runtime") or runtime_identity(selection)
        cache_key, nr_key = studio_cache.render_keys(s, item, identity)
        stage_key = studio_cache.model_stage_key(s, item, identity)
        cache_safe = identity.get("cacheable", True) and not post_only
        update_job(jid, runtime=identity, cache_key=cache_key, nr_key=nr_key,
                   coverage_key=studio_cache.processing_key(s, item, identity),
                   stage_key=stage_key,
                   cache_safe=cache_safe,
                   started_at=time.time(), work_path=str(folder / "work") if item["kind"] == "video" else None)

        def check_cancelled():
            if event.is_set():
                raise RenderCancelled()

        cached = None if s.diagnostic or not cache_safe else completed_match(cache_key, jid, check=check_cancelled)
        if cached:
            with mutex:
                if jobs.get(cached["id"]) is cached:
                    cache_leases.add(cached["id"])
                else:
                    cached = None
        if cached:
            try:
                paths = studio_cache.clone_result(cached, folder, check=check_cancelled)
                stat = Path(paths["result_path"]).stat()
                timing = {}
                if item["kind"] == "video":
                    actual_start = next((value for value in (cached.get("actual_start"),
                        cached.get("clip_start"), jobs[jid].get("clip_start")) if value is not None), 0)
                    preview_offset = cached.get("preview_offset")
                    timing = {"actual_start": actual_start,
                              "preview_offset": actual_start if preview_offset is None else preview_offset}
                    if cached.get("comparison"):
                        timing["comparison"] = cached["comparison"]
                    if not paths.get("preview_path"):
                        timing["preview_deferred"] = bool(cached.get("preview_deferred"))
                    studio_cache.clone_timeline(OUTPUTS, cached["id"], jid, check=check_cancelled)
                digest = cached.get("result_sha256") or studio_cache.digest_file(paths["result_path"], check=check_cancelled)
                hardware = GPU.public()
                with mutex:
                    check_cancelled()
                    update_job(jid, save=True, status="done", phase="done", progress=100, eta=None,
                        message="已复用相同设置的结果。", cache_hit=True, cache_mode="exact", reused_from=cached["id"],
                        **paths, **timing, result_sha256=digest,
                        result_stat=[stat.st_size, stat.st_mtime_ns], width=cached.get("width"), height=cached.get("height"),
                        output_profile=cached.get("output_profile", {}),
                        finished_at=time.time(), download=f"/api/jobs/{jid}/download",
                        preview=f"/api/jobs/{jid}/preview" if paths.get("preview_path") else None,
                        thumbnail=f"/api/jobs/{jid}/thumbnail" if paths.get("thumbnail_path") else None,
                        metrics={"cache_lookup_ms": round((time.monotonic() - started) * 1000, 3), "nr_evaluated_frames": 0}, hardware=hardware)
                    return
            finally:
                with mutex:
                    cache_leases.discard(cached["id"])
        stage_source, stage_target = None, None
        if item["kind"] == "image" and not s.layers and not s.diagnostic and cache_safe:
            stage_source = image_stage_match(nr_key, jid, check_cancelled)
            if stage_source:
                with mutex:
                    if jobs.get(stage_source["id"]) is stage_source and stage_source.get("stage_path"):
                        cache_leases.add(stage_source["id"])
                    else:
                        stage_source = None
            if stage_source:
                owner = stage_source["id"]
                try:
                    stage_target = folder / "nr-cache" / Path(stage_source["stage_path"]).name
                    studio_cache.link_or_copy(stage_source["stage_path"], stage_target, check_cancelled)
                except (OSError, ValueError):
                    stage_source, stage_target = None, None
                finally:
                    with mutex:
                        cache_leases.discard(owner)
        if item["kind"] == "video" and not s.diagnostic and cache_safe and not (folder / "work" / "checkpoint.json").exists():
            with mutex:
                candidates = [j for j in jobs.values() if j["id"] != jid and j.get("nr_key") == nr_key and j.get("cache_safe", True)]
            kind, fit = engine.SIZES[s.size]
            source_dimensions = item.get("width", 0), item.get("height", 0)
            # A VFG downscale can store visible frames at the delivery size.
            # Keep those checkpoints separate when switching interpolation, but
            # still allow the pre-composite model cache below to be reused.
            compact_possible = (kind == "fit" and all(source_dimensions)
                                and nvidia_video.capabilities(selection.profile)["interpolation"] == "vfg"
                                and all(out < src for out, src in zip(nr_video.fit_box(*source_dimensions, fit), source_dimensions)))

            for previous in sorted(candidates, key=lambda j: (j.get("created_at") or 0), reverse=True):
                if compact_possible and bool(previous.get("settings", {}).get("frame_interpolation")) != s.frame_interpolation:
                    continue
                with mutex:
                    if previous["id"] not in jobs:
                        continue
                    cache_leases.add(previous["id"])
                try:
                    # An encoded checkpoint already contains the delivery codec and quality.
                    same_video = all(previous.get("settings", {}).get(k) == getattr(s, k)
                                     for k in ("codec", "bitrate", "bitrate_mode", "cq", "bit_depth",
                                               "enc_preset", "frame_interpolation", "container"))
                    if studio_cache.clone_work(OUTPUTS / previous["id"] / "work", folder / "work", nr_key,
                                               check=check_cancelled, allow_encoded=same_video):
                        update_job(jid, reused_segments_from=previous["id"])
                        break
                finally:
                    with mutex:
                        cache_leases.discard(previous["id"])
            if not (folder / "work" / "nr").exists():
                neural_candidates = list(video_stage_candidates(stage_key, s, item, exclude=jid))
                for previous in sorted(neural_candidates, key=lambda j: (j.get("created_at") or 0), reverse=True):
                    with mutex:
                        if previous["id"] not in jobs:
                            continue
                        cache_leases.add(previous["id"])
                    try:
                        if studio_cache.clone_neural_cache(OUTPUTS / previous["id"] / "work", folder / "work", check=check_cancelled):
                            update_job(jid, reused_model_from=previous["id"])
                            break
                    finally:
                        with mutex:
                            cache_leases.discard(previous["id"])
        with mutex:
            pausing = jobs[jid].get("status") == "pausing"
            update_job(jid, save=True, status="pausing" if pausing else "running",
                       phase="pausing" if pausing else "initializing", progress=None, disk_warning=None,
                       message="正在完成当前片段并暂停…" if pausing else
                               "正在复用增强结果并合成…" if stage_source else "正在初始化渲染引擎…")
        group = ProcessGroup(event)
        with mutex:
            runners[jid] = group
        if stage_source:
            command = [engine.EXE, "--nr-recompose", str(stage_target), "--out", str(folder)] + model_args(s)
            update_job(jid, stage_cache_hit=True, cache_mode="composite", reused_from=stage_source["id"])
        else:
            command = build_command(s, item, folder, selection, nr_key, stage_key)
            if post_only:
                command.append("--post-only")
        render_started = time.monotonic()
        proc = group.start(command, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace", bufsize=1)
        lines = deque([f"DLSS 5 · {selection.name} · {selection.profile} · DXGI {selection.adapter}",
                       f"NR DLL SHA-256: {selection.sha256}", f"Runtime identity: {identity.get('digest', nr_key)}"], maxlen=60)
        pause_reason, pause_message = None, None
        image_metrics, image_layers = {}, []
        sr_fallback = False
        stream = group.stream_lines(proc, idle_timeout=900) if hasattr(group, "stream_lines") else engine._stream(proc)
        for line in stream:
            group.check()
            lines.append(line)
            # UpscaleTo can still finish the image after NGX refuses an SR pass.
            # Capture this before the rolling log discards the warning.
            if item["kind"] == "image" and "finishing the rest bilinear" in line:
                sr_fallback = True
            if item["kind"] == "image" and s.layers:
                if "NRMETRIC " in line:
                    image_metrics = json.loads(line.split("NRMETRIC ", 1)[1])
                elif "NRLAYER " in line:
                    image_layers.append(json.loads(line.split("NRLAYER ", 1)[1]))
            if line.startswith("NRSTATE "):
                try:
                    value = json.loads(line[8:])
                    if value.get("reason") in {"paused", "disk_space", "runtime_unstable"}:
                        pause_reason, pause_message = value["reason"], str(value["message"])
                except (KeyError, TypeError, ValueError):
                    pass
            values = progress_values(line)
            # A pause request remains visible while the current segment commits.
            if jobs[jid].get("status") == "pausing":
                values.pop("message", None)
            update_job(jid, log="\n".join(lines)[-6000:], **values)
        code = proc.wait()
        group.check()
        if code == 75 and item["kind"] == "video":
            coverage = studio_cache.checkpoint_coverage(folder / "work")
            total = int(coverage.get("total_frames") or jobs[jid].get("total_frames") or 0)
            committed = sum(int(span.get("frames") or 0) for span in coverage["ranges"])
            paused_progress = max(0, min(99, int(committed * 100 / total))) if total else 0
            update_job(jid, save=True, status="paused", phase=pause_reason or "paused",
                       message=pause_message or "已暂停，继续后会复用已完成片段。",
                       resumable=True, progress=paused_progress, paused_at=time.time(), metrics=coverage.get("metrics", {}))
            return
        if code:
            log = jobs[jid].get("log", "")
            if any(marker in log for marker in ("OutOfDate", "0xBAD0000C", "BAD0000C")):
                raise RuntimeError("显卡驱动与 DLSS 5 组件未能完成初始化，请检查驱动和处理日志。")
            raise RuntimeError("处理未完成，请展开处理日志查看原因。")
        files = list(folder.glob("*_nr.png")) if item["kind"] == "image" else [folder / ("result." + s.container)]
        if not files or not files[0].is_file() or files[0].stat().st_size == 0:
            raise RuntimeError("渲染引擎未生成结果文件，请查看处理日志。")
        render_seconds = time.monotonic() - render_started
        result = preview = files[0]
        preview_started = time.monotonic()
        stage_values = {}
        metrics = image_metrics
        if item["kind"] == "image":
            if s.layers:
                if (metrics.get("layers") != len(s.layers)
                        or metrics.get("nr_evaluated_frames") != len(s.layers)
                        or [layer.get("layer") for layer in image_layers] != list(range(1, len(s.layers)+1))):
                    raise RuntimeError("图像引擎未确认全部串联层，请检查版本和处理日志。")
                metrics["nr_layers"] = image_layers
            with Image.open(result) as image:
                width, height = image.size
            if s.layer_previews:
                hashes = {}
                first = 1 if (width, height) == (item["width"], item["height"]) else 0
                for i in range(first, len(s.layers)):
                    path = studio_cache.layer_preview(result, i)
                    if not path.is_file() or not studio_cache.regular(path):
                        raise RuntimeError(f"缺少第 {i} 层的预览，请检查图片引擎版本。")
                    with Image.open(path) as layer:
                        if layer.format != "PNG" or layer.size != (width, height):
                            raise RuntimeError(f"第 {i} 层的预览尺寸或格式异常。")
                        layer.verify()
                    hashes[str(i)] = studio_cache.digest_file(path, check=check_cancelled)
                stage_values["layer_sha256"] = hashes
            stage = next(iter((folder / "nr-cache").glob("*.nrstage")), None)
            if stage and not sr_fallback and stage.stat().st_size <= 256 * 1024 * 1024:
                stage_values.update(stage_path=str(stage), stage_sha256=studio_cache.digest_file(stage))
            elif stage:
                stage.unlink()
        else:
            info = nr_video.probe(engine.find_tool("ffprobe"), str(result))
            width, height = info["w"], info["h"]
            # Metadata only. Enumerating all committed segments here adds
            # no integrity guarantee and repeats the final checkpoint read.
            try:
                checkpoint = json.loads((folder / "work" / "checkpoint.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                checkpoint = {}
            metrics = checkpoint.get("metrics", {})
            if s.diagnostic:
                actual_frames = int(info.get("frames", 0) or metrics.get("frames", 0))
                evaluated_frames = int(metrics.get("nr_evaluated_frames") or 0)
                if actual_frames < 2 or not continuous_nr(metrics) or s.motion_vis:
                    raise RuntimeError("连续视频自检未完成足够的实际 NR 评估，请重新运行自检。")
                stage_values["validation"] = {"continuous_render": True, "frames": actual_frames,
                                               "nr_evaluated_frames": evaluated_frames,
                                               "width": width, "height": height, "passed": True}
            if checkpoint:
                actual_start = checkpoint.get("actual_start", checkpoint.get("source_start", jobs[jid].get("clip_start", 0)))
                stage_values.update(actual_start=actual_start, preview_offset=actual_start,
                                    output_profile=checkpoint.get("output", {}))
            profile = stage_values.setdefault("output_profile", {})
            if info.get("rate"):
                profile["frame_rate"] = info["rate"]
            if info.get("display_aspect_ratio"):
                profile["display_aspect_ratio"] = info["display_aspect_ratio"]
            if (profile.get("checkpoint_mode") == "append" and checkpoint.get("sealed")
                    and checkpoint.get("render_key") and checkpoint.get("duration")):
                stage_values["comparison"] = {"key": checkpoint["render_key"], "duration": checkpoint["duration"]}
            if ((s.container, profile.get("codec", s.codec)) not in engine.BROWSER_PLAYABLE
                    or source_preview_needed(info, result.suffix.lower())):
                preview = None
                if stage_values.get("comparison") and studio_previews.defer_display(info, profile):
                    stage_values["preview_deferred"] = True
                else:
                    update_job(jid, phase="preview", progress=None, message="增强已完成，正在生成预览…", eta=None)
                    try:
                        preview = studio_previews.build_result(result, folder / "result_preview.mp4", group,
                            NVENC_AVAILABLE, lambda values: update_job(jid, **values), info)
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                        group.check()
                        logging.info("Display preview failed. The verified master is available.", exc_info=True)
        thumbnail = result if item["kind"] == "image" else None
        if item["kind"] == "video":
            thumbnail = folder / "thumbnail.jpg"
            thumb_proc = group.start([engine.find_tool("ffmpeg"), "-nostdin", "-y", "-v", "error", "-i", str(preview or result),
                "-frames:v", "1", "-vf", "scale=160:-2", str(thumbnail)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            thumb_proc.wait()
            group.check()
            if not thumbnail.is_file():
                thumbnail = None
        stat = result.stat()
        metrics.setdefault("render_wall_ms", round(render_seconds * 1000, 3))
        metrics.update(pipeline_wall_ms=round(render_seconds * 1000, 3),
                       preview_wall_ms=round((time.monotonic() - preview_started) * 1000, 3),
                       task_wall_ms=round((time.monotonic() - started) * 1000, 3))
        integrity_started = time.monotonic()
        result_hash = studio_cache.digest_file(result, check=group.check)
        metrics["integrity_ms"] = round((time.monotonic() - integrity_started) * 1000, 3)
        metrics["task_wall_ms"] = round((time.monotonic() - started) * 1000, 3)
        group.check()
        # Mark the identity this job actually rendered with. Re-reading an OTA
        # update here could certify different weights and block the queue lock.
        evaluated = int(metrics.get("nr_evaluated_frames") or 0)
        if item["kind"] == "image" and not stage_source or item["kind"] == "video" and evaluated > 0 and not s.motion_vis:
            GPU.mark_verified(selection, identity)
        if item["kind"] == "video" and continuous_nr(metrics) and not s.motion_vis:
            continuous = getattr(GPU, "mark_continuous_verified", None)
            if callable(continuous):
                continuous(selection, identity)
        hardware = GPU.public()
        with mutex:
            group.check()
            message = "已复用增强阶段并生成新结果。" if stage_source else "处理完成，可以查看并下载结果。"
            if sr_fallback:
                message = "DLSS 超分未完成，剩余放大改用双线性插值。请检查超分组件和驱动，或改用原始尺寸。"
                stage_values.update(sr_fallback=True, cache_safe=False)
            if stage_values.get("output_profile", {}).get("requested_codec"):
                message = "显卡编码失败，已自动切换到 CPU 编码并完成导出。"
            if note := stage_values.get("output_profile", {}).get("interpolation_note"):
                message += note
            update_job(jid, save=True, status="done", phase="done", progress=100, eta=None,
                message=message,
                result_path=str(result), width=width, height=height, **stage_values,
                result_sha256=result_hash, result_stat=[stat.st_size, stat.st_mtime_ns],
                preview_path=str(preview) if preview else None, finished_at=time.time(), metrics=metrics,
                thumbnail_path=str(thumbnail) if thumbnail else None,
                thumbnail=f"/api/jobs/{jid}/thumbnail" if thumbnail else None,
                download=f"/api/jobs/{jid}/download", preview=f"/api/jobs/{jid}/preview" if preview else None,
                hardware=hardware)
        # The single render worker owns eviction. Scanning the other media
        # type cannot reclaim space added by this render.
        if item["kind"] == "video":
            trim_video_model_cache()
        elif stage_values.get("stage_path"):
            trim_stage_cache()
    except RenderCancelled:
        if shutdown_requested.is_set() and jobs[jid].get("resume_supported"):
            update_job(jid, save=True, status="paused", phase="paused", message="服务已退出，继续后会复用已完成片段。", resumable=True)
        else:
            update_job(jid, save=True, status="cancelled", phase="cancelled", message="已取消处理。", finished_at=time.time())
    except Exception as exc:
        message = str(exc) if isinstance(exc, TimeoutError) else \
                  "无法写入处理文件，请检查磁盘空间和文件夹权限。" if isinstance(exc, OSError) else str(exc)
        update_job(jid, save=True, status="error", phase="error", message=message, finished_at=time.time())
    finally:
        try:
            if group:
                if jobs.get(jid, {}).get("status") == "done":
                    identities = getattr(GPU, "identities", None)
                    group.close(write_pending=getattr(identities, "driver_write_pending", None))
                else:
                    group.close()
        finally:
            if item["kind"] == "image" and s.layer_previews and jobs.get(jid, {}).get("status") != "done":
                discard_layer_previews(jid)
            if item["kind"] == "video":
                clean_export_partials(jid, s.container)
                # A forced process exit bypasses the worker's own cleanup.
                try:
                    studio_cache.owned_path(OUTPUTS, f"{jid}/work/doubled.partial.nut").unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
            with mutex:
                runners.pop(jid, None)
                if cancellation.get(jid) is event:
                    cancellation.pop(jid, None)


def existing_submission(s):
    if shutdown_requested.is_set():
        raise HTTPException(503, "任务服务正在退出，请重新打开程序。")
    if s.request_id:
        previous = next((j for j in jobs.values() if j.get("request_id") == s.request_id), None)
        if previous:
            if {"layers": [], "layer_previews": False, **(previous.get("settings") or {})} != s.model_dump():
                raise HTTPException(409, "重复请求的参数不一致，请重新提交。")
            return {"id": previous["id"]}
    if sum(j.get("status") == "queued" for j in jobs.values()) >= 64:
        raise HTTPException(429, "等待队列已满，请等待部分任务完成后再添加。")


def validate_media(s, item):
    if (item["kind"] != "image" or s.hdr) and any(layer.light_guard or layer.denoise or layer.edge_restore for layer in s.layers):
        raise HTTPException(400, "保留光影、低清降噪和轮廓增强仅适用于 SDR 图片。")
    if s.layer_previews and item["kind"] != "image":
        raise HTTPException(400, "逐层对比仅适用于图片。")
    if item["kind"] == "video":
        if s.job_kind != "frame" and s.checkpoint_mode == "append" and s.container != "mp4":
            raise HTTPException(400, "直接追加仅支持 MP4，请选择自动或独立分段。")
        if (s.job_kind != "frame" and s.checkpoint_mode in ("stream", "append")
                and not stream_supported(s.codec, s.container, s.timing_mode, s.frame_interpolation, item.get("transfer"))):
            raise HTTPException(400, "当前设置不支持边增强边编码，请选择自动断点或无损断点。")
        tracks = item.get("audio_codecs")
        if tracks is None and s.audio == "copy":
            # Earlier indexes did not store a per-track codec list.
            info = nr_video.probe(engine.find_tool("ffprobe"), item["path"])
            tracks = [stream.get("codec_name", "") for stream in info.get("audio_streams", [])]
        nr_video.validate_audio(s.container, s.audio, tracks, s.preserve_media)
    if s.job_kind != "clip":
        return
    if item["kind"] != "video" or s.frames:
        raise HTTPException(400, "短片段需要视频素材，不能同时限制帧数。")
    duration = item.get("duration") or nr_video.probe(engine.find_tool("ffprobe"), item["path"])["duration"]
    if s.clip_start >= duration or s.clip_start + s.clip_duration > duration + .001:
        raise HTTPException(400, "片段超出视频范围，请调整起点或时长。")
    timeline = source_timeline_window(item, s.clip_start, 5)
    if not any(s.clip_start - .0000005 <= f["source_time"] < s.clip_start + s.clip_duration - .0000005
               for f in timeline["frames"]):
        raise HTTPException(400, "所选范围内没有完整视频帧，请扩大选区。")


@api.get("/api/assets/{aid}/timeline")
def asset_timeline(aid: str, time: float = 0, count: int = 21):
    if not math.isfinite(time) or time < 0:
        raise HTTPException(400, "时间点无效。")
    with mutex:
        item = assets.get(aid)
        if not item or item["kind"] != "video":
            raise HTTPException(404, "视频素材已失效，请重新上传。")
        snapshot = item.copy()
    try:
        return source_timeline_window(snapshot, time, count, write_cache=not storage_warning)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, IndexError) as exc:
        raise HTTPException(422, "无法读取原片帧时间，请检查素材。") from exc


@api.post("/api/jobs")
def start_job(s: Settings):
    validate_settings(s)
    with mutex:
        original = assets.get(s.asset_id)
        if original and original["kind"] == "video" and s.bitrate_mode == "auto":
            s.bitrate = engine.recommended_bitrate(s.size, original["width"], original["height"])
        if previous := existing_submission(s):
            return previous
        if not original or not Path(original["path"]).is_file():
            raise HTTPException(400, "请先上传素材。")
        item = original.copy()
        if s.job_kind == "frame":
            source = assets.get(s.source_asset_id)
            if item["kind"] != "image" or not source or source["kind"] != "video" or s.frame_time is None:
                raise HTTPException(400, "单帧测试缺少原视频或时间点，请重新测试。")
    try:
        validate_media(s, item)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except (OSError, RuntimeError, subprocess.SubprocessError, IndexError) as exc:
        raise HTTPException(422, "无法核对视频时间或音轨，请检查素材。") from exc
    try:
        selection = GPU.prepare()
        identity = runtime_identity(selection)
        cache_key, nr_key = studio_cache.render_keys(s, item, identity)
        coverage_key = studio_cache.processing_key(s, item, identity)
        stage_key = studio_cache.model_stage_key(s, item, identity)
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, str(exc)) from exc
    with mutex:
        # Another request may have committed, or cleanup may have removed
        # this asset during the slow pre-flight outside the registry lock.
        if previous := existing_submission(s):
            return previous
        if assets.get(s.asset_id) is not original or not Path(item["path"]).is_file() or (
                s.job_kind == "frame" and assets.get(s.source_asset_id) is not source):
            raise HTTPException(409, "素材已变化，请重新上传。")
        original.update(source_sha256=item["source_sha256"], fingerprint_stat=item["fingerprint_stat"])
        jid = uuid.uuid4().hex
        jobs[jid] = {"id": jid, "status": "queued", "phase": "queued", "message": "准备开始处理…", "log": "",
            "request_id": s.request_id, "asset_id": s.asset_id, "source_asset_id": s.source_asset_id,
            "job_kind": s.job_kind, "frame_time": s.frame_time, "clip_start": s.clip_start if s.job_kind == "clip" else 0,
            "settings": s.model_dump(), "created_at": time.time(), "queued_at": time.time(),
            "queue_version": 1, "resume_supported": item["kind"] == "video", "runtime": identity,
            "cache_key": cache_key, "nr_key": nr_key, "cache_hit": False,
            "coverage_key": coverage_key, "stage_key": stage_key,
            "diagnostic": s.diagnostic, "name": "连续视频自检" if s.diagnostic else "",
            "work_path": str(OUTPUTS / jid / "work") if item["kind"] == "video" else None}
        try:
            persist()
        except OSError as exc:
            jobs.pop(jid)
            raise HTTPException(507, "任务无法保存，请检查磁盘空间和文件夹权限。") from exc
        submit_queued(jid)
        return {"id": jid}


@api.get("/api/diagnostics")
def diagnostics():
    try:
        selection = GPU.prepare()
        identity = runtime_identity(selection)
    except RuntimeError:
        identity = None
    with mutex:
        return studio_diagnostics.snapshot(GPU.public(), identity, jobs)


@api.post("/api/diagnostics/self-test")
def diagnostic_self_test():
    aid = uuid.uuid4().hex
    folder = UPLOADS / aid
    with mutex:
        uploading_ids.add(aid)
    try:
        GPU.prepare()
        item = studio_diagnostics.create_self_test_asset(folder, engine.find_tool("ffmpeg"),
            lambda path: nr_video.probe(engine.find_tool("ffprobe"), str(path)))
        with mutex:
            assets[aid] = item
            persist()
        return start_job(Settings(asset_id=aid, diagnostic=True, codec="h264_cpu", container="mp4", bit_depth=8,
                                  bitrate_mode="manual", bitrate=1500, warmup_frames=0))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise HTTPException(503, str(exc)) from exc
    finally:
        with mutex:
            uploading_ids.discard(aid)
            if aid not in assets and folder.exists():
                remove_folder(folder, UPLOADS)


@api.get("/api/jobs")
def recent_jobs(offset: int = 0, limit: int = 20, source: str | None = None):
    with mutex:
        ordered = sorted(jobs.values(), key=lambda j: (j.get("created_at") or 0), reverse=True)
        if source:
            ordered = [j for j in ordered if (j.get("source_asset_id") or j.get("asset_id")) == source]
        positions = queue_positions()
        page = ordered[max(0, offset):max(0, offset)+max(1, min(limit, 50))]
        active = sorted((j for j in ordered if j["status"] in ACTIVE), key=lambda j: positions.get(j["id"], 0))
        return {"jobs": [public_job(j, positions) for j in page], "total": len(ordered),
                "active": [public_job(j, positions) for j in active]}


@api.get("/api/history/sources")
def history_sources():
    with mutex:
        groups = {}
        for job in sorted(jobs.values(), key=lambda j: (j.get("created_at") or 0), reverse=True):
            aid = job.get("source_asset_id") or job.get("asset_id")
            if aid not in groups:
                groups[aid] = {"id": aid, "name": assets.get(aid, {}).get("name", "素材已清理"), "count": 0}
            groups[aid]["count"] += 1
        return {"sources": list(groups.values())}


class JobLabel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=80)
    favorite: bool | None = None

    @model_validator(mode="after")
    def validate_patch(self):
        if not self.model_fields_set or any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError("请提供版本名称或满意标记，不能传入空值。")
        return self


@api.patch("/api/jobs/{jid}")
def label_job(jid: str, label: JobLabel):
    with mutex:
        if jid not in jobs:
            raise HTTPException(404, "任务不存在，可能已被清理。")
        changes = label.model_dump(exclude_unset=True)
        if "name" in changes:
            changes["name"] = changes["name"].strip()
        commit_transition(jobs[jid], **changes)
        return public_job(jobs[jid])


@api.get("/api/jobs/{jid}")
def job_status(jid: str, poll: bool = False):
    with mutex:
        job = jobs.get(jid)
        if not job:
            raise HTTPException(404, "任务不存在，可能已被清理。")
        brief = poll and job.get("status") in ACTIVE
        result = public_job(job, progress_only=brief, coverage=False)
        preview_path = job.get("preview_path")
    # Never hold the queue lock while listing committed files. A terminal
    # poll returns the full detail, including the normal download metadata.
    if not brief:
        attach_coverage(result)
    # Opening a history row restores its embedded asset without calling the
    # asset info endpoint. Migrate old direct-play decisions only on demand,
    # never on a list, a progress poll or while holding the queue lock.
    if not poll:
        if result.get("preview") and preview_path and not Path(preview_path).is_file():
            result["preview"] = None
        for key in ("asset", "source_asset"):
            asset = result.get(key)
            if (asset and asset["kind"] == "video"
                    and asset.get("preview_status") in {"not_needed", "ready"}):
                try:
                    result[key] = asset_info(asset["id"])
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                    result.pop(key, None)
    return result


@api.post("/api/jobs/{jid}/cancel")
def cancel_job(jid: str):
    with mutex:
        if jid not in jobs:
            raise HTTPException(404, "任务不存在。")
        if jobs[jid]["status"] not in RETAINED:
            return public_job(jobs[jid])
        immediate = jobs[jid]["status"] in {"queued", "paused"}
        if immediate:
            commit_transition(jobs[jid], status="cancelled", phase="cancelled", message="已取消处理。", finished_at=time.time())
            cancellation.pop(jid, None)
        else:
            cancellation.setdefault(jid, threading.Event()).set()
            update_job(jid, save=True, status="cancelling", phase="cancelling", message="正在取消处理…")
        group = runners.get(jid)
    if group:
        group.cancel()
    return job_status(jid)


@api.post("/api/jobs/{jid}/pause")
def pause_job(jid: str):
    with mutex:
        job = jobs.get(jid)
        if not job:
            raise HTTPException(404, "任务不存在。")
        if job["status"] not in {"queued", "running", "pausing"}:
            return public_job(job)
        if job["status"] == "queued":
            commit_transition(job, status="paused", phase="paused", message="已暂停等待任务。", paused_at=time.time())
            cancellation.pop(jid, None)
            return public_job(job)
        if not job.get("resume_supported"):
            raise HTTPException(409, "图片任务不能在处理中暂停，可取消后重新处理。")
        try:
            folder = studio_cache.owned_path(OUTPUTS, jid)
            folder.mkdir(exist_ok=True)
            (folder / "pause.request").write_text("pause", encoding="ascii")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(507, "暂停请求无法保存，请检查磁盘空间。") from exc
        message = "正在停止最终编码并保存进度…" if job["phase"] == "encoding" else "正在完成当前片段并暂停…"
        update_job(jid, save=True, status="pausing", phase="pausing", message=message)
        return public_job(job)


@api.post("/api/jobs/{jid}/resume")
def resume_job(jid: str):
    with mutex:
        job = jobs.get(jid)
        if not job:
            raise HTTPException(404, "任务不存在。")
        if job.get("phase") == "environment_changed":
            raise HTTPException(409, job.get("message"))
        if job["status"] in ACTIVE or job["status"] == "done":
            return public_job(job)
        if job["status"] != "paused" and not job.get("resume_supported"):
            raise HTTPException(409, "此任务需要重新开始。")
        if job.get("asset_id") not in assets or not Path(assets[job["asset_id"]]["path"]).is_file():
            raise HTTPException(400, "源素材已失效，请重新上传。")
        if sum(j.get("status") == "queued" for j in jobs.values()) >= 64:
            raise HTTPException(429, "等待队列已满，请稍后继续。")
        try:
            marker = studio_cache.owned_path(OUTPUTS, jid + "/pause.request")
            studio_cache.owned_path(OUTPUTS, jid + "/work")
            marker.unlink(missing_ok=True)
        except OSError as exc:
            raise HTTPException(507, "暂停标记无法移除，请检查目录权限。") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        commit_transition(job, status="queued", phase="queued", message="已加入队列，继续时会复用已完成片段。",
                   queued_at=time.time(), finished_at=None)
        submit_queued(jid)
        return public_job(job)


def merge_source_ranges(ranges):
    """Collapse overlap for the workbench track. Do not fill gaps between clips."""
    merged = []
    for start, end in sorted(ranges):
        if not math.isfinite(start) or not math.isfinite(end) or start >= end:
            continue
        if merged and start <= merged[-1]["source_end"]:
            merged[-1]["source_end"] = max(merged[-1]["source_end"], end)
        else:
            merged.append({"source_start": start, "source_end": end})
    return merged


def coverage_for(item, nr_key=None, coverage_key=None, *, compact=False):
    if item["kind"] != "video":
        return []
    source = studio_cache.source_fingerprint(item)
    ranges = []
    for job in jobs.copy().values():
        candidate = assets.get(job.get("asset_id"))
        if not candidate or candidate.get("source_sha256") != source or nr_key and job.get("nr_key") != nr_key \
                or coverage_key and job.get("coverage_key") != coverage_key:
            continue
        try:
            coverage = studio_cache.checkpoint_coverage(studio_cache.owned_path(OUTPUTS, job["id"] + "/work"))
        except ValueError:
            continue
        spans = coverage["ranges"]
        if not spans and job.get("status") == "done" and studio_cache.valid_result(job) and item["kind"] == "video":
            start = job.get("clip_start", 0)
            duration = job.get("settings", {}).get("clip_duration", 0) if job.get("job_kind") == "clip" else item.get("duration", 0)
            spans = [{"start": 0, "end": duration, "source_start": start, "source_end": start + duration}]
        for span in spans:
            if compact:
                try:
                    ranges.append((float(span["source_start"]), float(span["source_end"])))
                except (ValueError, TypeError, KeyError):
                    continue
            else:
                ranges.append({**span, "job_id": job["id"], "nr_key": job.get("nr_key"),
                               "coverage_key": job.get("coverage_key"), "status": job.get("status")})
    return merge_source_ranges(ranges) if compact else ranges


@api.get("/api/coverage")
def source_coverage(asset_id: str, nr_key: str | None = None, coverage_key: str | None = None):
    with mutex:
        item = assets.get(asset_id)
        if not item:
            raise HTTPException(404, "素材已失效，请重新上传。")
        snapshot = item.copy()
    return {"asset_id": asset_id, "ranges": coverage_for(snapshot, nr_key, coverage_key)}


@api.post("/api/cache/lookup")
def cache_lookup(settings: Settings, compact: bool = False):
    validate_settings(settings)
    with mutex:
        item = assets.get(settings.asset_id)
        if not item:
            raise HTTPException(404, "素材已失效，请重新上传。")
        if item["kind"] == "video" and settings.bitrate_mode == "auto":
            settings.bitrate = engine.recommended_bitrate(settings.size, item["width"], item["height"])
        item = item.copy()
    try:
        selection = GPU.prepare()
        identity = runtime_identity(selection)
    except (RuntimeError, OSError) as exc:
        raise HTTPException(503, str(exc)) from exc
    key, nr_key = studio_cache.render_keys(settings, item, identity)
    coverage_key = studio_cache.processing_key(settings, item, identity)
    stage_key = studio_cache.model_stage_key(settings, item, identity)
    safe = identity.get("cacheable", True)
    cached = completed_match(key) if safe else None
    stage = image_stage_match(nr_key) if item["kind"] == "image" and not settings.layers and safe else None
    video_stage = safe and item["kind"] == "video" and any(video_stage_candidates(stage_key, settings, item))
    return {"cache_key": key, "nr_key": nr_key, "stage_key": stage_key, "coverage_key": coverage_key, "cacheable": safe, "exact": bool(cached),
            "job_id": cached["id"] if cached else None, "stage_reusable": bool(stage or video_stage),
            "ranges": coverage_for(item, coverage_key=coverage_key, compact=compact)}


@api.get("/api/jobs/{jid}/timeline")
def job_timeline(jid: str, time: float = 0, count: int = 5):
    if not math.isfinite(time) or time < 0:
        raise HTTPException(400, "时间点无效。")
    with mutex:
        job = jobs.get(jid)
        if not job:
            raise HTTPException(404, "任务不存在。")
        if not job.get("resume_supported"):
            return {"frames": [], "exact": False}
    try:
        return studio_cache.timeline_window(studio_cache.owned_path(OUTPUTS, jid + "/work"), time, count)
    except (OSError, ValueError, TypeError, IndexError):
        return {"frames": [], "exact": False}


def live_job(jid):
    with mutex:
        job = jobs.get(jid)
        asset = assets.get(job["asset_id"]) if job else None
        if not job or not job.get("resume_supported") or not asset or asset.get("kind") != "video":
            raise HTTPException(404, "找不到可播放的视频任务。")
        item, status = asset.copy(), job["status"]
        finished = job.copy() if status == "done" and job.get("comparison") else None
    try:
        if finished:
            snap = live_preview.finished(studio_cache.owned_path(OUTPUTS, jid), finished)
        else:
            work = studio_cache.owned_path(OUTPUTS, jid + "/work")
            snap = live_preview.snapshot(work, item.get("source_sha256"))
    except live_preview.INVALID:
        snap = None
    return status, item, snap


@api.get("/api/jobs/{jid}/live")
def live_status(jid: str):
    status, item, snap = live_job(jid)
    data = {"status": status, "available": 0}
    if snap:
        data.update(available=snap.end, duration=snap.duration, origin=snap.origin, version=snap.key,
                    sound=bool(item.get("audio_codecs")), fps=item.get("fps"))
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


class LiveResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        if not live_preview.READERS.acquire(blocking=False):
            busy = JSONResponse({"detail": "预览正在切换，请稍后重试。"}, 429, headers={"Cache-Control": "no-store"})
            return await busy(scope, receive, send)
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A seek can interrupt the response between reads as well as during one.
            live_preview.READERS.release()
            await self.body_iterator.aclose()


@lru_cache(maxsize=8)
def live_source_info(source, stamp):
    """Reuse only metadata from the same file revision across rapid seeks."""
    return nr_video.probe(engine.find_tool("ffprobe"), str(source))


@api.get("/api/jobs/{jid}/live/window")
def live_window(jid: str, version: str, start: float):
    _, item, snap = live_job(jid)
    if not snap or version != snap.key:
        raise HTTPException(409, "播放范围已变化，请重新获取已完成的部分。")
    if not 0 <= start < snap.end:
        raise HTTPException(416, "该位置尚未完成。")
    try:
        source = Path(item["path"])
        stamp = source.stat()
        if item.get("fingerprint_stat") != [stamp.st_size, stamp.st_mtime_ns]:
            raise HTTPException(409, "原片已变化，请重新导入。")
        info = live_source_info(source, (stamp.st_size, stamp.st_mtime_ns))
        # Include a short tail now. A separate seek past the last video PTS
        # could otherwise yield audio alone for a fractional final window.
        end = min(snap.end, start + live_preview.WINDOW)
        if snap.end - end < 1:
            end = snap.end
        parts = None if snap.parts is None else [p for p in snap.parts if p["start"] < end and p["end"] > start]
        params = (engine.find_tool("ffmpeg"), source, info, snap, parts, start, end, bool(item.get("audio_codecs")))
        args = live_preview.command(*params)
        accelerated = live_preview.command(*params, nvdec=True) if prefer_preview_nvdec(info, window=True) else None
    except live_preview.INVALID:
        raise HTTPException(409, "暂时无法读取预览，已保存的进度不受影响。")
    return LiveResponse(live_preview.stream(snap.path, parts, args, accelerated), media_type="video/mp4",
                        headers={"Cache-Control": "no-store", "X-Preview-End": str(end)})


def playback_files(jid):
    job = jobs.get(jid)
    if not job or job["status"] != "done" or not job.get("resume_supported") or not job.get("preview_path"):
        raise HTTPException(404, "没有可用的视频结果。")
    try:
        source = studio_cache.owned_path(OUTPUTS, Path(job["preview_path"]).relative_to(OUTPUTS))
        target = studio_cache.owned_path(OUTPUTS, jid + "/playback-720.mp4")
    except (OSError, ValueError):
        raise HTTPException(404, "预览不可用。")
    if not source.is_file() or not target.parent.is_dir():
        raise HTTPException(404, "预览已失效。")
    return source, target


@api.post("/api/jobs/{jid}/playback")
def prepare_playback(jid: str):
    # Triggered only after repeated stalls. A duplicate request can keep playing
    # the normal result instead of occupying a second encoder.
    with mutex:
        source, target = playback_files(jid)
        if target.is_file():
            return {"url": f"/api/jobs/{jid}/playback/preview"}
        if playback_runners or shutdown_requested.is_set():
            return {"url": None}
        group = ProcessGroup(priority=0x4000 if os.name == "nt" else 0)
        playback_runners[jid] = group
    try:
        if studio_previews.playback(source, target, group, NVENC_AVAILABLE):
            return {"url": f"/api/jobs/{jid}/playback/preview"}
    except (RenderCancelled, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        logging.info("Comparison proxy unavailable", exc_info=True)
    finally:
        group.close()
        with mutex:
            playback_runners.pop(jid, None)
    return {"url": None}


@api.get("/api/jobs/{jid}/playback/preview")
def playback_preview(jid: str):
    with mutex:
        _, path = playback_files(jid)
        if not path.is_file():
            raise HTTPException(404, "流畅预览尚未准备好。")
    return MediaResponse(path, media_type="video/mp4")


@api.post("/api/vram")
def estimate_vram(s: Settings):
    with mutex:
        item = assets.get(s.asset_id)
        if not item:
            raise HTTPException(404, "素材不存在。")
    return studio_vram.estimate(item, s, GPU)


def video_master(jid):
    job = jobs.get(jid)
    if not job or job.get("status") != "done" or not job.get("resume_supported") or not job.get("result_path"):
        raise HTTPException(404, "请先完成视频处理。")
    try:
        path = studio_cache.owned_path(OUTPUTS, Path(job["result_path"]).relative_to(OUTPUTS))
        if path.parent == OUTPUTS / jid and path.is_file():
            return path
    except (OSError, ValueError):
        pass
    raise HTTPException(404, "成片已被移动或删除。")


def rebuild_preview(jid, source, target, group):
    def progress(values):
        with mutex:
            group.check()
            result_previews[jid].update(status="running", progress=values["progress"])

    try:
        group.check()
        with mutex:
            job = jobs[jid].copy()
            result_previews[jid]["status"] = "running"
        if not studio_cache.valid_result(job, check=group.check):
            raise studio_previews.DisplayError("成片已改变，无法与原片核对。请检查下载文件。")
        studio_previews.build_result(source, target, group, NVENC_AVAILABLE, progress)
        with mutex:
            update_job(jid, save=True, preview_path=str(target), preview_deferred=False, preview_error=None,
                       preview=f"/api/jobs/{jid}/preview?v={uuid.uuid4().hex}")
    except RenderCancelled:
        pass
    except studio_previews.DisplayError as exc:
        update_job(jid, preview_error=str(exc))
    except Exception:
        logging.exception("Could not rebuild the result preview")
        update_job(jid, preview_error="预览生成失败，请检查磁盘空间和成片。原文件未改动。")


@api.get("/api/jobs/{jid}/display-preview")
def display_status(jid: str):
    with mutex:
        video_master(jid)
        if jid in result_previews:
            return result_previews[jid].copy()
        job = jobs[jid]
        preview = job.get("preview") if job.get("preview_path") and Path(job["preview_path"]).is_file() else None
        return {"status": "idle", "preview": preview, "error": job.get("preview_error")}


@api.post("/api/jobs/{jid}/display-preview")
def start_display(jid: str):
    with mutex:
        source = video_master(jid)
        if jid in result_previews:
            return result_previews[jid].copy()
        if playback_runners or shutdown_requested.is_set():
            raise HTTPException(409, "请等待当前预览生成完毕。")
        try:
            target = studio_cache.owned_path(OUTPUTS, jid + "/result_preview.mp4")
            if target == source:
                raise ValueError()
        except (OSError, ValueError):
            raise HTTPException(409, "预览目录已改变，请检查成片。")
        group = ProcessGroup()
        playback_runners[jid] = group
        jobs[jid].pop("preview_error", None)
        queued = {"status": "queued", "progress": 0}
        result_previews[jid] = queued.copy()

        def release(_):
            try:
                group.close()
            finally:
                with mutex:
                    preview_futures.pop(jid, None)
                    result_previews.pop(jid, None)
                    playback_runners.pop(jid, None)

        try:
            future = preview_worker.submit(rebuild_preview, jid, source, target, group)
        except RuntimeError as exc:
            release(None)
            raise HTTPException(503, "服务正在退出。") from exc
        preview_futures[jid] = future
        future.add_done_callback(release)
        return queued


@api.post("/api/jobs/{jid}/display-preview/cancel")
def cancel_display(jid: str):
    with mutex:
        if jid in result_previews and not preview_futures[jid].cancel():
            result_previews[jid]["status"] = "cancelling"
            playback_runners[jid].cancel()
        return display_status(jid)


def sequence_view(jid):
    state = sequences.get(jid, {})
    return {key: state.get(key, value) for key, value in dict(
        status="idle", frames=0, total=0, reused=0, bit_depth=None, transfer=None,
        message="", download=None).items()}


def run_sequence(jid, source, digest, depth, group):
    def update(**values):
        with mutex:
            if not group.cancelled.is_set():
                sequences[jid].update(values)

    result = dict(status="error", message="PNG 导出失败，请检查磁盘空间和视频文件后重试。")
    try:
        folder = studio_sequence.export(source, digest, depth, group, update)
        result = dict(status="done", folder=folder, message="PNG 序列已就绪。",
                      download=f"/api/jobs/{jid}/sequence/download")
    except studio_sequence.SequenceError as exc:
        result["message"] = str(exc)
    except RenderCancelled:
        pass
    except Exception:
        logging.exception("PNG export failed")
    finally:
        group.close()
        with mutex:
            sequence_runners.pop(jid, None)
            if group.cancelled.is_set():
                result = dict(status="cancelled", message="已取消，重新导出时将校验并复用完整帧。")
            sequences[jid].update(result)


@api.post("/api/jobs/{jid}/sequence")
def start_sequence(jid: str, depth: Literal["auto", "8", "16"] = "auto"):
    with mutex:
        source = video_master(jid)
        if jid in sequence_runners:
            return sequence_view(jid)
        if sequence_runners or jid in sequence_downloads or shutdown_requested.is_set():
            raise HTTPException(409, "请等待当前序列导出或下载完成。")
        group = ProcessGroup(priority=0x4000 if os.name == "nt" else 0)
        sequence_runners[jid] = group
        sequences[jid] = dict(status="running", message="正在校验成片…")
        try:
            sequence_worker.submit(run_sequence, jid, source, jobs[jid].get("result_sha256"), depth, group)
        except RuntimeError as exc:
            sequence_runners.pop(jid)
            sequences.pop(jid)
            group.close()
            raise HTTPException(503, "服务正在退出。") from exc
        return sequence_view(jid)


@api.get("/api/jobs/{jid}/sequence")
def sequence_status(jid: str):
    with mutex:
        video_master(jid)
        return sequence_view(jid)


@api.post("/api/jobs/{jid}/sequence/cancel")
def cancel_sequence(jid: str):
    with mutex:
        video_master(jid)
        group = sequence_runners.get(jid)
        if group:
            sequences[jid].update(status="cancelling", message="正在取消序列导出…")
            group.cancel()
        return sequence_view(jid)


@api.get("/api/jobs/{jid}/sequence/download")
def download_sequence(jid: str):
    class Archive(StreamingResponse):
        # BackgroundTask is not guaranteed to run on a disconnected client.
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                with mutex:
                    sequence_downloads.discard(jid)

    with mutex:
        source = video_master(jid)
        state = sequences.get(jid, {})
        if state.get("status") != "done" or jid in sequence_downloads:
            raise HTTPException(409, "序列尚未就绪或正在下载。")
        try:
            folder = studio_cache.owned_path(source.parent, state["folder"].name)
            manifest = studio_cache.owned_path(folder, "manifest.json")
            if not manifest.is_file():
                raise ValueError()
        except (ValueError, OSError) as exc:
            raise HTTPException(404, "序列已失效，请重新导出。") from exc
        response = Archive(studio_sequence.archive(folder, state["total"]), media_type="application/zip",
                           headers={"Content-Disposition": f'attachment; filename="sequence-{jid[:8]}.zip"',
                                    "Cache-Control": "no-store"})
        sequence_downloads.add(jid)
        return response


@api.get("/api/jobs/{jid}/layers/{index}")
def layer_image(jid: str, index: int):
    with mutex:
        job = jobs.get(jid, {})
        if job.get("status") != "done" or str(index) not in job.get("layer_sha256", {}):
            raise HTTPException(404, "没有对应的逐层预览。")
        try:
            image = studio_cache.layer_preview(job["result_path"], index)
            path = studio_cache.owned_path(OUTPUTS, Path(jid) / image.name)
            if not path.is_file():
                raise ValueError()
        except (ValueError, OSError):
            raise HTTPException(404, "逐层预览已失效，请重新处理。") from None
        return MediaResponse(path)


@api.get("/api/jobs/{jid}/{action}")
def result_file(jid: str, action: str):
    with mutex:
        job = jobs.get(jid, {})
        if job.get("status") != "done" or action not in {"download", "preview", "thumbnail"}:
            raise HTTPException(404, "结果尚未准备好。")
        path = job.get({"download": "result_path", "preview": "preview_path", "thumbnail": "thumbnail_path"}[action])
        if not path or not Path(path).is_file():
            raise HTTPException(404, "此预览或结果已失效，请重新处理。")
        return MediaResponse(path, filename=Path(path).name if action == "download" else None)


class Cleanup(BaseModel):
    keep_asset_ids: list[str] = Field(default_factory=list, max_length=100)
    keep_job_ids: list[str] = Field(default_factory=list, max_length=100)
    include_results: bool = False
    preview_token: str | None = None


@api.get("/api/cache")
def cache_stats():
    with mutex:
        stage_paths = [Path(j["stage_path"]) for j in jobs.values() if j.get("stage_path")]
        summary = {"assets": len(assets), "jobs": len(jobs),
                   "reusable_results": sum(j.get("status") == "done" and bool(j.get("cache_key"))
                                           and j.get("cache_safe", True) for j in jobs.values())}
    stages = 0
    for path in stage_paths:
        try:
            stages += path.stat().st_size
        except FileNotFoundError:
            continue
    return {**summary, "bytes": folder_bytes(UPLOADS) + folder_bytes(OUTPUTS),
            "stage_bytes": stages, "stage_budget": 1024 * 1024 * 1024,
            "free_disk_bytes": shutil.disk_usage(OUTPUTS).free}


def cleanup_scope(request):
    leases = cache_leases | set(runners) | set(playback_runners) | set(sequence_runners) | sequence_downloads
    return studio_cleanup.scope(request, jobs, assets, leases,
                                uploading_ids | source_preview_queued | set(still_runners), time.time())


def cleanup_plan(request):
    with mutex:
        snapshot = cleanup_scope(request)
    try:
        preview = studio_cleanup.scan(snapshot, OUTPUTS, UPLOADS, request.include_results)
    except OSError as exc:
        raise HTTPException(409, "目录正在变化或不可读取，请刷新预览后重试。") from exc
    return snapshot, preview


@api.post("/api/cache/preview")
def preview_cleanup(request: Cleanup):
    return cleanup_plan(request)[1]


@api.post("/api/cache/cleanup")
def cleanup_cache(request: Cleanup):
    if not request.preview_token:
        raise HTTPException(409, "请先预览本次清理范围。")
    snapshot, preview = cleanup_plan(request)
    pending = []
    with mutex:
        if request.preview_token != preview["preview_token"] or snapshot != cleanup_scope(request):
            raise HTTPException(409, "清理范围已变化，请刷新预览后重试。")
        # Reserve only the paths in the confirmed plan. A persistence failure
        # must leave both records and files untouched. Subsequent file I/O
        # happens outside the registry lock, after detaching those records.
        for entry in preview["items"]:
            parent, records = (UPLOADS, assets) if entry["kind"] == "asset" else (OUTPUTS, jobs)
            key = entry["id"]
            pending.append((entry, parent, records, records.pop(key)))
        try:
            persist()
        except OSError as exc:
            for entry, _, records, record in pending:
                records[entry["id"]] = record
            raise HTTPException(507, "记录未能保存，未清理文件。请检查磁盘空间。") from exc
        for entry, _, _, _ in pending:
            if entry["kind"] != "asset":
                sequences.pop(entry["id"], None)
    removed, skipped, freed = 0, [], 0
    for entry, parent, records, record in pending:
        try:
            if not entry["record_only"]:
                folder = parent / entry["id"]
                reclaimable = studio_cleanup.reclaimable_bytes(folder)
                remove_folder(folder, parent)
                freed += reclaimable
            removed += 1
        except (OSError, ValueError):
            skipped.append((records, record))
    if skipped:
        with mutex:
            for records, record in skipped:
                records[record["id"]] = record
            try:
                persist()
            except OSError as exc:
                raise HTTPException(507, "部分文件被占用，恢复记录未能保存，请检查磁盘空间。") from exc
    return {"removed": removed, "freed_bytes": freed, "skipped": len(skipped)}


api.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="studio")
