"""Gradio UI for video2dlssnr — two tabs (Image / Video) over the same DLSS NR knobs.

Image tab runs the CLI  (out/video2dlssnr.exe --nr-run);
Video tab runs the streaming script (nr_video.py) and shows a live fps/progress line.

    start.bat            # installs gradio if needed, then launches this
"""

import tempfile
from pathlib import Path
import importlib
import os
import subprocess
import sys


def _ensure(module, pip_name=None):
    """Install a dependency on first run so the release needs no separate setup step."""
    try:
        importlib.import_module(module)
    except ImportError:
        print(f"installing {pip_name or module} ...", flush=True)
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", pip_name or module])


_ensure("gradio")

import gradio as gr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gpu_runtime import GpuRuntime
from nr_video import find_tool  # noqa: E402  (same ffmpeg lookup as the video script)

from render_engine import (ROOT, EXE, NRV, OUT_DIR, STYLES, PRESETS, SR_PRESETS, SIZES, CODECS,
    CONTAINERS, QUALITIES, AUDIO, PRORES_PROFILES, nr_model_args, fit_box, custom_size_args,
    size_args_image, size_args_video, BROWSER_PLAYABLE, make_preview, _stream)


def select_model(args, video=False):
    """Use the same verified GPU library and network preset as Studio."""
    if not (Path(ROOT) / "dlss5-components.json").is_file():
        return  # Older standalone CLI installations have a root DLL only.
    selection = GpuRuntime(ROOT).prepare()
    args.extend(["--adapter", str(selection.adapter), "--dll-dir", str(selection.dll_dir)])
    if video:
        args.extend(["--nvidia-profile", selection.profile, "--gpu-luid", selection.luid])
    index = args.index("--nr-preset") + 1
    if args[index] == "0" and selection.nr_preset:
        args[index] = str(selection.nr_preset)


def output_directory():
    # Gradio jobs are independent of Studio history and must never reuse
    # another request's target just because the user chose the same name.
    os.makedirs(OUT_DIR, exist_ok=True)
    return tempfile.mkdtemp(prefix="gradio-", dir=OUT_DIR)


def run_image(image, size, width, height, scale, sr_preset, style, preset, intensity,
              local_structure, local_tone, skin, global_tone, detail, color, ui_correction,
              auto_mask, hdr):
    if not image:
        return None, "请先上传一张图片，再开始增强。"
    destination = output_directory()
    args = [EXE, "--nr-run", "--in", image, "--out", destination, "--nr-sr-preset", SR_PRESETS[sr_preset]]
    args += nr_model_args(style, preset, intensity, local_structure, local_tone, skin,
                          global_tone, detail, color, ui_correction, auto_mask, hdr)
    args += size_args_image(image, size, width, height, scale)
    try:
        select_model(args)
    except RuntimeError as exc:
        return None, str(exc)
    p = subprocess.run(args, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       text=True, encoding="utf-8", errors="replace")
    log = (p.stdout or "") + (p.stderr or "")
    if p.returncode != 0:
        return None, f"处理失败（退出码 {p.returncode}）\n\n{log[-4000:]}"
    results = list(Path(destination).glob("*_nr.png"))
    if len(results) != 1 or not results[0].is_file() or not results[0].stat().st_size:
        return None, "未生成唯一有效的结果图片，请查看下方日志。\n\n" + log[-4000:]
    return str(results[0]), log[-2000:]


# What a browser <video> tag plays (gradio's own list). Anything else gets a small H.264 preview
# copy so the result is visible in the UI; the real file is untouched and offered for download.
def run_video(video, engine, motion, motion_vis, size, width, height, scale, sr_preset, style,
              preset, intensity, local_structure, local_tone, skin, global_tone, detail, color,
              ui_correction, auto_mask, hdr, codec_label, container, quality, cq, bitrate,
              bit_depth, enc_preset, prores_profile, audio, frames):
    if not video:
        yield None, None, "请先上传一段视频，再开始增强。"
        return
    destination = output_directory()
    codec = CODECS[codec_label]
    if container not in CONTAINERS[codec]:
        container = CONTAINERS[codec][0]
    base = os.path.splitext(os.path.basename(video))[0]
    tag = "_flow" if motion_vis else "_nr"
    out = os.path.join(destination, f"{base}{tag}.{container}")
    args = [sys.executable, NRV, "--in", video, "--out", out,
            "--nr-motion-engine", engine, "--nr-motion", "1" if motion else "0",
            "--codec", codec, "--enc-preset", enc_preset, "--bit-depth", str(int(bit_depth)),
            "--prores-profile", prores_profile, "--audio", audio,
            "--nr-sr-preset", SR_PRESETS[sr_preset]]
    if QUALITIES[quality] is not None:
        args += ["--cq", str(QUALITIES[quality])]
    else:
        args += ["--cq", str(int(cq)), "--bitrate", str(int(bitrate))]
    args += nr_model_args(style, preset, intensity, local_structure, local_tone, skin,
                          global_tone, detail, color, ui_correction, auto_mask, hdr)
    args += size_args_video(size, width, height, scale)
    if motion_vis:
        args += ["--nr-motion-vis"]
    if int(frames) > 0:
        args += ["--frames", str(int(frames))]

    try:
        select_model(args, video=True)
    except RuntimeError as exc:
        yield None, None, str(exc)
        return
    proc = subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", bufsize=1)
    status = ""
    for line in _stream(proc):
        status = line.strip()
        yield None, None, status
    proc.wait()
    if proc.returncode != 0 or not Path(out).is_file() or not Path(out).stat().st_size:
        yield None, None, status + f"\n\n处理失败（退出码 {proc.returncode}）。"
        return
    if (container, codec) in BROWSER_PLAYABLE:  # h264 is always 8-bit, av1 10-bit plays fine
        yield out, out, status + f"\n\n已完成 → {out}"
        return
    yield None, out, status + f"\n\n已完成 → {out}\n正在生成浏览器预览…"
    prev = make_preview(out)
    note = "" if prev else "\n当前格式无法在浏览器预览，请下载原始结果文件。"
    yield prev, out, status + f"\n\n已完成 → {out}" + note


def nr_controls():
    """Build the shared NR control set; returns the list of components in argument order."""
    with gr.Row():
        style = gr.Dropdown(list(STYLES), value="电影", label="画面风格")
        preset = gr.Dropdown(list(PRESETS), value="默认", label="渲染预设")
        intensity = gr.Slider(0.0, 2.0, value=1.0, step=0.05, label="增强强度")
    with gr.Accordion("细节调整 · 肤色、结构与色彩", open=False):
        with gr.Row():
            local_structure = gr.Slider(0.0, 2.0, value=1.0, step=0.05, label="局部结构")
            local_tone = gr.Slider(0.0, 2.0, value=1.0, step=0.05, label="局部色调")
        with gr.Row():
            skin = gr.Slider(-1.0, 2.0, value=-1.0, step=0.05, label="肤色修复（-1 为默认）")
            global_tone = gr.Slider(-1.0, 2.0, value=-1.0, step=0.05, label="全局色调（-1 为默认）")
        with gr.Row():
            detail = gr.Slider(0.0, 2.0, value=1.0, step=0.05, label="细节融合（0 为原图）")
            color = gr.Slider(0.0, 1.0, value=1.0, step=0.05, label="色彩融合")
        with gr.Row():
            ui_correction = gr.Checkbox(value=False, label="界面元素修正")
            auto_mask = gr.Checkbox(value=False, label="自动遮罩")
            hdr = gr.Checkbox(value=False, label="HDR 线性色彩")
    return [style, preset, intensity, local_structure, local_tone, skin, global_tone, detail,
            color, ui_correction, auto_mask, hdr]


def size_controls(default):
    """Resolution preset + the Custom fields (width / height / scale, shown for Custom).

    Returns [size, width, height, scale, sr_preset]. Line 1: the size preset. Line 2: the DLSS SR
    model for the upscale (always shown) and the Custom fields, hidden until Custom is chosen.
    In Custom, width / height win when set (one side keeps the aspect, both = exact size); with both
    at 0 the scale factor is used.
    """
    with gr.Row():
        size = gr.Dropdown(list(SIZES), value=default, label="输出尺寸", info="分辨率预设保留原始比例，竖屏素材会自动适配。")
    custom = default == "自定义"
    with gr.Row():
        sr_preset = gr.Dropdown(list(SR_PRESETS), value="自动选择（推荐）",
                                label="超分辨率模型")
        width = gr.Number(value=0, precision=0, minimum=0, label="宽度 / 像素（0 为自动）",
                          visible=custom)
        height = gr.Number(value=0, precision=0, minimum=0, label="高度 / 像素（0 为自动）",
                           visible=custom)
        scale = gr.Slider(1.0, 4.0, value=2.0, step=0.05, label="放大倍数（宽高均为 0 时生效）",
                          visible=custom)
    size.change(lambda s: [gr.update(visible=s == "自定义")] * 3,
                inputs=size, outputs=[width, height, scale])
    return [size, width, height, scale, sr_preset]


with gr.Blocks(title="DLSS 影像增强工作台") as demo:
    gr.HTML('<header class="studio-header"><div><span class="eyebrow">VIDEO2DLSSNR / 本地工作台</span><h1>让每一帧，更清晰。</h1><p>DLSS 超分辨率与神经渲染，为图片与视频补充细节。</p></div><span class="local-badge">● 本机处理</span></header>')
    gr.Markdown("上传素材 → 调整效果 → 开始增强 → 保存结果", elem_classes="workflow")
    with gr.Tabs():
        with gr.Tab("图片增强"):
            with gr.Row(equal_height=False):
                with gr.Column(scale=1, min_width=320, elem_classes="input-panel"):
                    gr.Markdown("### 01 / 图片素材")
                    img_in = gr.Image(type="filepath", image_mode=None, label="上传原图", height=280, sources=["upload", "clipboard"])
                    gr.Markdown("### 02 / 增强设置")
                    i_size = size_controls("×2")
                    i_nr = nr_controls()
                    i_btn = gr.Button("开始增强图片 →", variant="primary", size="lg")
                with gr.Column(scale=1, min_width=320, elem_classes="result-panel"):
                    gr.Markdown("### 03 / 增强结果")
                    img_out = gr.Image(label="结果预览 · PNG", type="filepath", format="png", height=480, interactive=False)
                    gr.Markdown("增强完成后，可在预览区下载图片。结果会自动保存在本机。", elem_classes="helper")
                    i_log = gr.Textbox(label="处理状态", value="等待上传图片", lines=4, interactive=False)
            i_btn.click(run_image, inputs=[img_in] + i_size + i_nr, outputs=[img_out, i_log])

        with gr.Tab("视频增强"):
            with gr.Row(equal_height=False):
                with gr.Column(scale=1, min_width=320, elem_classes="input-panel"):
                    gr.Markdown("### 01 / 视频素材")
                    vid_in = gr.Video(label="上传视频", height=280, sources=["upload"])
                    gr.Markdown("### 02 / 增强设置")
                    v_size = size_controls("4K (3840×2160)")
                    v_nr = nr_controls()
                    with gr.Accordion("运动与时序 · 减少帧间闪烁", open=False):
                        v_engine = gr.Dropdown([("自动选择（推荐）", "auto"), ("NVIDIA 光流", "nvof"), ("NVIDIA 快速光流（长边 1280）", "nvof-fast"), ("LK 光流", "lk")], value="auto", label="运动估计引擎")
                        with gr.Row():
                            v_motion = gr.Checkbox(value=True, label="启用运动补偿")
                            v_vis = gr.Checkbox(value=False, label="显示光流（调试）")
                    with gr.Accordion("导出设置 · 格式与画质", open=True):
                        with gr.Row():
                            v_codec = gr.Dropdown(list(CODECS), value="HEVC / H.265 · 显卡编码", label="视频编码", scale=2)
                            v_container = gr.Dropdown(CONTAINERS["hevc_nvenc"], value="mp4", label="文件格式")
                        v_quality = gr.Dropdown(list(QUALITIES), value="高画质（CQ 19）", label="输出画质")
                        with gr.Row():
                            v_cq = gr.Slider(0, 51, value=19, step=1, label="质量值 CQ（越低越清晰）", visible=False)
                            v_bitrate = gr.Number(value=0, precision=0, minimum=0, label="码率 / kbit/s（0 为自动）", visible=False)
                        with gr.Accordion("更多编码选项", open=False):
                            v_depth = gr.Radio([10, 8], value=10, label="色彩位深")
                            v_enc = gr.Dropdown(["p1", "p2", "p3", "p4", "p5", "p6", "p7"], value="p5", label="编码预设（p7 质量最高）")
                            v_prores = gr.Dropdown(PRORES_PROFILES, value="hq", label="ProRes 规格", visible=False)
                            v_audio = gr.Dropdown([("自动选择", "auto"), ("保留原音轨", "copy"), ("AAC", "aac"), ("Opus", "opus"), ("FLAC 无损", "flac"), ("移除音频", "none")], value="auto", label="音频处理")
                            v_frames = gr.Number(value=0, precision=0, minimum=0, label="处理帧数（0 为全部）")
                    v_btn = gr.Button("开始增强视频 →", variant="primary", size="lg")
                with gr.Column(scale=1, min_width=320, elem_classes="result-panel"):
                    gr.Markdown("### 03 / 增强结果")
                    vid_out = gr.Video(label="视频预览", height=420, interactive=False)
                    gr.Markdown("部分格式会生成兼容预览，下载文件保留你选择的画质与格式。", elem_classes="helper")
                    v_file = gr.File(label="下载完整视频", interactive=False)
                    v_log = gr.Textbox(label="处理进度", value="等待上传视频", lines=4, interactive=False)

            def on_codec(label, container):
                allowed = CONTAINERS[CODECS[label]]
                return (gr.update(choices=allowed, value=container if container in allowed else allowed[0]),
                        gr.update(visible=CODECS[label] == "prores"))

            v_codec.change(on_codec, inputs=[v_codec, v_container], outputs=[v_container, v_prores])
            v_quality.change(lambda q: (gr.update(visible=q == "自定义"), gr.update(visible=q == "自定义")), inputs=v_quality, outputs=[v_cq, v_bitrate])
            v_btn.click(run_video,
                        inputs=[vid_in, v_engine, v_motion, v_vis] + v_size + v_nr
                        + [v_codec, v_container, v_quality, v_cq, v_bitrate, v_depth, v_enc,
                           v_prores, v_audio, v_frames], outputs=[vid_out, v_file, v_log])
    gr.Markdown("视频保持原有帧率，不插帧。输出文件自动保存至 ui_out 文件夹。", elem_classes="studio-footer")

if __name__ == "__main__":
    from ui_style import CSS, THEME
    demo.queue().launch(inbrowser=True, theme=THEME, css=CSS)
