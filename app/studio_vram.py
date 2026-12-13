"""Advisory working-set estimate. Never override settings or gate a render."""
import math

import nr_video
import nvidia_video
import render_engine
import video_pipeline


MIB = 1024**2


def _frame_range(item, settings):
    """Approximate the PTS plan from metadata, without decoding or seeking the asset."""
    fps = item.get("fps") or 25
    segment = max(1, math.ceil(settings.segment_seconds * fps))
    clip = settings.job_kind == "clip"
    start = math.ceil(settings.clip_start * fps - .000001) if clip else 0
    frames = item.get("frame_count") or math.ceil((item.get("duration") or 0) * fps)
    if clip:
        stop = math.ceil((settings.clip_start + settings.clip_duration) * fps - .000001)
        frames = min(frames or stop, stop) - start
    frames = max(1, frames or settings.frames or segment)
    if settings.frames:
        frames = min(frames, settings.frames)
    return fps, segment, start, frames


def _segment_groups(item, settings, serial_size=None):
    fps, segment, start, frames = _frame_range(item, settings)
    # Match the Studio CLI's default 0.25 s seam. Pre-roll may precede a trim.
    overlap = min(30, max(2, round(fps * .25)))
    if serial_size:
        cap = video_pipeline.serial_segment_cap(serial_size, fps, settings.warmup_frames, overlap)
        segment = min(segment, cap)
    # A long recording has many identical middle segments. Keep a run length
    # rather than iterating over hours of footage on each slider edit.
    offset = 0
    while offset < frames:
        warm = min(start + offset, settings.warmup_frames)
        full = (frames - offset - overlap) // segment
        repeats = max(1, full) if warm == settings.warmup_frames else 1
        yield warm + min(frames - offset, segment + overlap), repeats
        offset += segment * repeats


def _stack_plan(item, settings, render, output, profile):
    native = (item["width"], item["height"])
    # External VSR runs after the stack, so NR still sees the native grid.
    vsr = (render != native and render == output and min(native) >= 360
           and item.get("transfer") not in ("smpte2084", "arib-std-b67")
           and not settings.motion_vis and nvidia_video.capabilities(profile)["upscale"])
    size = native if vsr else render
    rows = [{"render_scale": layer.render_scale, "detail": layer.detail} for layer in settings.layers]
    groups = list(_segment_groups(item, settings))
    counts = (count for count, repeats in groups for _ in range(repeats))
    mode = video_pipeline.choose_stack_mode(rows, native, size, counts,
                                            protect_subtitles=settings.protect_subtitles)
    # Each stage writes RGBA16 until the next stage finishes. The model cache
    # has a separate, whole-job budget and only accepts complete stages.
    resident = mode == "resident"
    streaming = video_pipeline.prefer_stream(
        getattr(settings, "checkpoint_mode", "auto"), sum(n for _, n in groups), render, _frame_range(item, settings)[3]
    ) and video_pipeline.stream_supported(
        settings.codec, getattr(settings, "container", "mp4"), getattr(settings, "timing_mode", "preserve"),
        settings.frame_interpolation, item.get("transfer"))
    direct = (getattr(settings, "checkpoint_mode", "auto") in ("append", "auto")
              and getattr(settings, "container", "mp4") == "mp4")
    largest = cached = 0
    for count, repeats in _segment_groups(item, settings, size):
        largest = max(largest, count)
        if resident or streaming:
            continue
        amounts = [video_pipeline.stack_cache_bytes(size, row["render_scale"], count) for row in rows]
        for _ in range(repeats):
            before = cached
            for amount in amounts:
                if cached + amount <= video_pipeline.STACK_CACHE_BUDGET:
                    cached += amount
            if cached == before:
                break
    scratch = math.ceil(math.prod(size) * 8 * largest * min(2, len(rows) - 1) / MIB)
    segment_frames = max(count for count, _ in groups) if resident else largest
    return size, {"mode": mode, "segment_frames": segment_frames, "cache_mb": math.ceil(cached / MIB),
                  "checkpoint_mode": ("append" if direct else "stream") if streaming else "lossless",
                  "raw_mb": 0 if resident else scratch, "saved_raw_mb": scratch if resident else 0}


def estimate(item, settings, gpu):
    # The renderer uses the DXGI adapter. CUDA ordinals, name matching and GPU 0
    # are all ambiguous on systems with more than one NVIDIA card.
    selected = gpu.selection
    total = None
    if selected:
        try:
            total = next((a.get("vram_mb") for a in gpu.enumerate_fn()
                          if a["luid"] == selected.luid and a["index"] == selected.adapter), None)
        except (RuntimeError, OSError):
            pass
    width, height = item["width"], item["height"]
    mode, value = render_engine.SIZES[settings.size]
    output = nr_video.fit_box(width, height, value) if mode == "fit" else (width, height)
    render = nr_video.tool_size({"w": width, "h": height}, *output)
    video = item["kind"] == "video" and settings.job_kind != "frame"
    layers = getattr(settings, "layers", None) or [settings]
    size, stack = render, None
    if video and len(layers) > 1:
        size, stack = _stack_plan(item, settings, render, output, getattr(selected, "profile", None))
    pixels = math.prod(render) / MIB
    grid = math.prod(size) / MIB
    models = [grid * layer.render_scale ** 2 for layer in layers]
    delivery = math.prod(output) / MIB

    def budget(resident):
        stages = []

        def add(name, mb):
            stages.append({"name": name, "mb": math.ceil(mb)})

        # A planning envelope anchored to the measured 720p preset B footprint
        # (~540–648 MiB). Serial passes reuse a single working set. Resident
        # passes keep each model, motion and temporal history alive together.
        model = sum(models) if resident else max(models)
        if resident:
            # Match CheckStackBudget in nr_resident_stack.inc. Its model-grid
            # allowance includes motion buffers and 48 extra bytes for history.
            add("运行库与画面缓冲", 512 + 56 * grid)
            add("层间合成缓冲", 16 * grid * len(layers))
            if settings.motion:
                add("运动估计", 32 * model)
            add("神经增强", 220 * len(layers) + (120 if settings.motion else 152) * model)
        else:
            add("运行库与画面缓冲", 320 + 64 * pixels)
            if video and settings.motion:
                add("运动估计", 48 + 32 * model)
            if not (video and settings.motion_vis):
                add("神经增强", 176 * model)
        if render != (width, height):
            add("超分辨率", 192 + 80 * pixels)
        if video and any(layer.stability for layer in layers):
            history = sum(m for m, layer in zip(models, layers) if layer.stability) if resident else model
            add("时序稳定", 48 * history)
        # A/V encoding and frame interpolation use separate sequential processes.
        peak = sum(s["mb"] for s in stages)
        if video and settings.frame_interpolation:
            add("补帧", 384 + 160 * max(delivery, pixels))
        if video and settings.codec.endswith("_nvenc"):
            add("显卡编码", 160 + delivery * (150 if settings.bit_depth > 8 else 80))
        return max(peak, *(s["mb"] for s in stages)), stages

    peak, stages = budget(False)
    if stack:
        resident_peak, resident_stages = budget(True)
        stack.update(serial_mb=peak, resident_mb=resident_peak)
        if stack["mode"] == "resident":
            peak, stages = resident_peak, resident_stages
    warning = bool(total and peak > total * .8)
    if warning and stack and stack["mode"] == "resident":
        message = "预计显存占用较高。可减少层数或降低推理比例。"
    elif warning:
        message = "预计显存占用较高，可降低推理比例或输出尺寸，也可保留设置继续。"
    elif not total:
        message = "未能确认渲染显卡容量，仅提供粗略估算。"
    else:
        message = "按阶段估算峰值，未计入桌面和其他应用占用。"
    result = {"adapter": selected.name if selected else "", "estimated_mb": peak,
              "total_mb": total or None, "stages": stages, "warning": warning, "message": message}
    if stack:
        result["stack"] = stack
    return result
