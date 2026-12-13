"""Advisory working-set estimate. Never override settings or gate a render."""
import math

import nr_video
import render_engine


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
    pixels = math.prod(render) / 1024**2
    layers = getattr(settings, "layers", None) or [settings]
    model = pixels * max(layer.render_scale for layer in layers) ** 2
    delivery = math.prod(output) / 1024**2
    stages = []

    def add(name, mb):
        stages.append({"name": name, "mb": math.ceil(mb)})

    # A planning envelope anchored to the measured 720p preset B footprint
    # (~540–648 MiB). Texture/workspace allowances scale with their own grid.
    # A/V encoding and frame interpolation use separate sequential processes.
    add("运行库与画面缓冲", 320 + 64 * pixels)
    if video and settings.motion:
        add("运动估计", 48 + 32 * model)
    if render != (width, height):
        add("超分辨率", 192 + 80 * pixels)
    if not (video and settings.motion_vis):
        add("神经增强", 176 * model)
    if video and any(layer.stability for layer in layers):
        add("时序稳定", 48 * model)
    peak = sum(s["mb"] for s in stages)
    if video and settings.frame_interpolation:
        add("补帧", 384 + 160 * max(delivery, pixels))
    if video and settings.codec.endswith("_nvenc"):
        add("显卡编码", 160 + delivery * (150 if settings.bit_depth > 8 else 80))
    peak = max(peak, *(s["mb"] for s in stages))
    warning = bool(total and peak > total * .8)
    if warning:
        message = "预计显存占用较高，可降低推理比例或输出尺寸，也可保留设置继续。"
    elif not total:
        message = "未能确认渲染显卡容量，仅提供粗略估算。"
    else:
        message = "按阶段估算峰值，未计入桌面和其他应用占用。"
    return {"adapter": selected.name if selected else "", "estimated_mb": peak,
            "total_mb": total or None, "stages": stages, "warning": warning, "message": message}
