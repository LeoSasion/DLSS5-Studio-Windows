"""Rendering settings and helpers shared by the Studio API and legacy UI. No UI imports."""
import os
import sys
import subprocess
import time
from nr_video import AUDIO as CLI_AUDIO, OUTPUT_CONTAINERS as CONTAINERS, PRORES_PROFILES, find_tool, fit_box
from process_runner import FFMPEG_PROGRESS_ARGS, FFmpegProgress

ROOT = os.path.dirname(os.path.abspath(__file__))
EXE = os.path.join(ROOT, "out", "video2dlssnr.exe")
NRV = os.path.join(ROOT, "nr_video.py")
OUT_DIR = os.path.join(ROOT, "ui_out")
# Studio passes the selected, verified NR directory from dlss5-components.json.
# Standalone engine calls must supply --dll-dir when no root fallback is installed.

STYLES = {"默认": 0, "自然": 1, "电影": 2}
PRESETS = {"默认": 0, "预设 1": 1, "预设 2": 2, "预设 3": 3}
# DLSS Super Resolution model preset for the upscale stage. Default = the driver picks per mode;
# The Studio exposes only DLSS 5 NR; the internal SR stage stays on driver default.
SR_PRESETS = {"自动选择（推荐）": "default"}

# Output size presets. Fixed sizes fit inside the box keeping the aspect (a portrait clip gets the
# box turned); "自定义" uses the width / height fields (height 0 = keep aspect).
SIZES = {
    "原始尺寸（不放大）": ("scale", 1.0),
    "×1.5": ("scale", 1.5),
    "×2": ("scale", 2.0),
    "×3": ("scale", 3.0),
    "720p (1280×720)": ("fit", "1280x720"),
    "1080p (1920×1080)": ("fit", "1920x1080"),
    "1440p (2560×1440)": ("fit", "2560x1440"),
    "4K (3840×2160)": ("fit", "3840x2160"),
    "5K (5120×2880)": ("fit", "5120x2880"),
    "8K (7680×4320)": ("fit", "7680x4320"),
    "自定义": ("custom", None),
}

AUDIO = [name for name in CLI_AUDIO if name != "pcm"]

# Video codecs: label -> nr_video.py --codec. NVENC = GPU, the rest run on the CPU.
CODECS = {
    "HEVC / H.265 · 显卡编码": "hevc_nvenc",
    "H.264 · 显卡编码": "h264_nvenc",
    "H.264 · CPU 编码": "h264_cpu",
    "AV1 · 显卡编码": "av1_nvenc",
    "AV1 · CPU 编码": "av1_svt",
    "ProRes · CPU 编码": "prores",
    "FFV1 无损 · CPU 编码": "ffv1",
}
QUALITIES = {  # constant-quality targets (lower = better); "自定义" opens the CQ / bitrate fields
    "极高画质（CQ 15）": 15,
    "高画质（CQ 19）": 19,
    "均衡（CQ 23）": 23,
    "节省空间（CQ 28）": 28,
    "自定义": None,
}


def windows_build():
    return sys.getwindowsversion().build if sys.platform == "win32" else 0


def default_video_codec(build, available):
    """Keep the OS's default format when hardware encoding is unavailable."""
    hardware, software = ("av1_nvenc", "av1_svt") if build >= 22000 else ("h264_nvenc", "h264_cpu")
    return hardware if available.get(hardware, False) else software


def recommended_bitrate(size, width=1920, height=1080):
    kind, value = SIZES[size]
    long_edge = max(map(int, value.split("x"))) if kind == "fit" else max(width, height)
    return 6000 if long_edge <= 1920 else 9000 if long_edge <= 2560 else 12000


def nr_model_args(style, preset, intensity, local_structure, local_tone, skin, global_tone,
                  detail, color, ui_correction, auto_mask, hdr):
    """The NR model + composite flags shared by both tabs (same names as the CLI)."""
    a = ["--nr-style", str(STYLES[style]), "--nr-preset", str(PRESETS[preset]),
         "--nr-intensity", str(intensity), "--nr-local-structure", str(local_structure),
         "--nr-local-tone", str(local_tone), "--nr-skin", str(skin),
         "--nr-global-tone", str(global_tone), "--nr-detail", str(detail),
         "--nr-color", str(color), "--nr-ui-correction", "1" if ui_correction else "0"]
    if auto_mask:
        a += ["--nr-auto-mask"]
    if hdr:
        a += ["--nr-hdr"]
    return a


def custom_size_args(width, height, scale):
    """Custom: width / height win (one side = aspect kept, both = exact size); else the scale."""
    a = []
    if int(width or 0) > 0:
        a += ["--nr-width", str(int(width))]
    if int(height or 0) > 0:
        a += ["--nr-height", str(int(height))]
    if not a and float(scale or 1.0) != 1.0:
        a += ["--nr-scale", str(float(scale))]
    return a


def size_args_image(image, size, width, height, scale):
    """--nr-width/--nr-height/--nr-scale for the CLI, from the size preset (the CLI has no --nr-fit)."""
    kind, val = SIZES[size]
    if kind == "scale":
        return ["--nr-scale", str(val)] if val != 1.0 else []
    if kind == "fit":
        from PIL import Image
        with Image.open(image) as im:
            w, h = im.size
        ow, oh = fit_box(w, h, val)
        return ["--nr-width", str(ow), "--nr-height", str(oh)]
    return custom_size_args(width, height, scale)


def size_args_video(size, width, height, scale):
    kind, val = SIZES[size]
    if kind == "scale":
        return ["--nr-scale", str(val)] if val != 1.0 else []
    if kind == "fit":
        return ["--nr-fit", val]
    return custom_size_args(width, height, scale)


BROWSER_PLAYABLE = {("mp4", "h264_nvenc"), ("mp4", "h264_cpu"), ("mp4", "av1_nvenc"), ("mp4", "av1_svt"),
                    ("webm", "av1_nvenc"), ("webm", "av1_svt")}


def preview_filters(info, width, height):
    """Use the same color conversion for a seek still and the full display proxy."""
    from nr_video import colour_tags
    from video_pipeline import sdr_proxy_filter
    rgb = info.get("matrix") == "gbr"
    conversion = sdr_proxy_filter(info, rgb_input=rgb, bounds=(width, height))
    if not conversion:
        matrix, primaries, transfer = colour_tags(info)
        conversion = (f"zscale=pin={primaries}:tin={transfer}:min={'gbr' if rgb else matrix}:"
                      f"rin={'full' if info.get('range') == 'pc' else 'limited'}:p=bt709:t=bt709:m=bt709:r=limited,"
                      f"scale='min({width},iw)':'min({height},ih)':force_original_aspect_ratio=decrease:"
                      "force_divisible_by=2:flags=bicubic")
    return [conversion, "format=yuv420p", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"]


def make_preview(out, runner=None, nvenc=True, progress=None, destination=None, *, playback=False, info=None):
    """An explicitly SDR H.264 display proxy; the high-precision master is untouched."""
    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        return None
    prev = str(destination) if destination is not None else os.path.splitext(out)[0] + "_preview.mp4"
    from nr_video import probe
    from video_pipeline import prefer_preview_nvdec, PREVIEW_NVDEC, PREVIEW_DOWNLOAD
    if info is None:
        info = probe(find_tool("ffprobe"), out)
    filters = preview_filters(info, 1280, 720) if playback else preview_filters(info, 1920, 1080)
    # The comparison result is always muted. Preserve every frame timestamp.
    strict = ["-xerror"] if playback else []
    audio_map = ["-an"] if playback else ["-map", "0:a:0?"]
    common = [ffmpeg, "-y", "-nostdin", "-v", "error", *strict]
    inputs = ["-i", out, "-map", f"0:v:{info.get('video_ordinal',0)}", *audio_map, "-vf"]
    timing = ["-fps_mode", "passthrough", "-enc_time_base", "1/1000000",
              "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
    # A 5.1(side) master may decode as six unlabelled channels. The AAC
    # encoder rejects that layout. Only the browser copy needs stereo.
    audio = [] if playback else ["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "128k"]
    tail = [*audio, "-video_track_timescale", "1000000", "-movflags", "+faststart", prev]
    hardware = ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "24", "-b:v", "0"]
    software = ["-c:v", "libopenh264", "-b:v", "8M", "-allow_skip_frames", "0"]
    attempts = [(False, software)]
    if nvenc:
        attempts.insert(0, (False, hardware))
        if prefer_preview_nvdec(info):
            attempts.insert(0, (True, hardware))
    # Converting downloaded P010 to planar 10-bit keeps the samples but can
    # drop their siting. Restore it before zscale resizes and tone maps them.
    download = PREVIEW_DOWNLOAD
    siting = info.get("chroma_location")
    if siting in ("left", "center", "topleft", "top", "bottomleft", "bottom"):
        download += ",setparams=chroma_location=" + siting
    for accelerated, venc in attempts:
        decoder = PREVIEW_NVDEC if accelerated else ()
        graph = ",".join([download, *filters] if accelerated else filters)
        command = [*common, *decoder, *inputs, graph, *timing, *venc, *tail]
        if runner and hasattr(runner,"stream_lines"):
            command = command[:1] + FFMPEG_PROGRESS_ARGS + command[1:]
            process = runner.start(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding="utf-8", errors="replace", bufsize=1)
            try:
                parser = FFmpegProgress()
                last_advance = time.monotonic()
                for line in runner.stream_lines(process, idle_timeout=900):
                    if (current := parser.feed(line)) is not None:
                        frame, elapsed_us, _ = current
                        last_advance = time.monotonic()
                        if progress:
                            percent = min(99, int(100 * elapsed_us / 1000000 / max(.000001, info["duration"])))
                            progress({"phase":"preview","progress":percent,"message":f"正在生成浏览器预览… {percent}%",
                                      "preview_seconds":elapsed_us / 1000000,"preview_frame":frame})
                    if time.monotonic()-last_advance>900:
                        raise TimeoutError("浏览器预览长时间没有编码进展；增强母版与完成片段仍保留。")
                runner.check()
                code=process.wait()
            finally:
                # Windows releases the output handle only after FFmpeg exits.
                # A cancelled caller must be able to unlink its partial file.
                if process.poll() is None:
                    runner.terminate()
        else:
            code=subprocess.run(command,capture_output=True,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).returncode
        if code == 0:
            return prev
    return None


def _stream(proc):
    """Yield output lines, splitting on both \\r (progress bar) and \\n for live updates."""
    buf = ""
    while True:
        ch = proc.stdout.read(1)
        if not ch:
            break
        if ch in "\r\n":
            if buf.strip():
                yield buf
            buf = ""
        else:
            buf += ch
    if buf.strip():
        yield buf
