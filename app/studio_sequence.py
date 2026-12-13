"""Export a completed master to resumable, presentation-ordered RGB PNGs."""
import hashlib
from contextlib import contextmanager
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import zipfile
import zlib

import nr_video
from studio_cache import CheckpointDigests, digest_file, owned_path
from video_pipeline import atomic_json


class SequenceError(ValueError):
    """An actionable, path-free message for the Studio API."""


def colour_plan(info, depth):
    matrix, primaries, transfer = nr_video.colour_tags(info)
    rgb = info["pix_fmt"].startswith(("bgr", "rgb", "gbr"))
    hdr = transfer in {"smpte2084", "arib-std-b67"}
    depth = (16 if hdr else 8) if depth == "auto" else int(depth)
    if depth not in (8, 16) or hdr and depth != 16:
        raise SequenceError("HDR 序列需要 16 位 PNG，请选择自动或 16 位。")
    # Explicit numeric AVColor* values keep untrusted stream tags out of filters.
    try:
        m = 0 if rgb else {"bt709": 1, "fcc": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7,
                           "bt2020nc": 9, "bt2020c": 10}[matrix]
        p = {"bt709": 1, "bt470m": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7,
             "bt2020": 9, "smpte431": 11, "smpte432": 12}[primaries]
        t = {"bt709": 1, "gamma22": 4, "gamma28": 5, "smpte170m": 6, "smpte240m": 7, "linear": 8,
             "iec61966-2-1": 13, "bt2020-10": 14, "bt2020-12": 15, "smpte2084": 16,
             "arib-std-b67": 18}[transfer]
    except KeyError as exc:
        raise SequenceError("成片的色彩空间暂不支持精确转换，已保留原文件。") from exc
    # Keep PQ/HLG and HDR primaries. Convert SDR pixels to sRGB before tagging.
    out_p, out_t = (p, t) if hdr else (1, 13)
    full = info["range"] == "pc" or rgb and info["range"] == "unknown"
    planar, packed = ("gbrp16le", "rgb48be") if depth == 16 else ("gbrp", "rgb24")
    filters = (f"zscale=matrixin={m}:primariesin={p}:transferin={t}:rangein={'full' if full else 'limited'}"
               f":matrix=0:primaries={out_p}:transfer={out_t}:range=full:dither=ordered,"
               f"format={planar},format={packed}")
    metadata = dict(bit_depth=depth, transfer=transfer if hdr else "sRGB",
                    primaries=primaries if hdr else "bt709", range="full", cicp=[out_p, out_t, 0, 1])
    return metadata, filters


def timeline(ffprobe, source, info, group):
    # Scan in presentation order. Retain integer ticks and the original time
    # base, including non-zero first PTS, B-frames and variable-rate material.
    command = [ffprobe, "-v", "error", "-select_streams", str(info["video_index"]), "-show_frames",
               "-show_entries", "frame=best_effort_timestamp,duration,pkt_duration:stream=time_base",
               "-of", "compact=p=1:nk=0", str(source)]
    times, time_base, last = [], None, 0
    with group.start(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                     encoding="utf-8", errors="replace") as process:
        for line in process.stdout:
            group.check()
            kind, *pairs = line.strip().split("|")
            fields = dict(p.split("=", 1) for p in pairs if "=" in p)
            if kind == "stream":
                time_base = fields["time_base"]
            elif kind == "frame":
                pts = int(fields["best_effort_timestamp"])
                if times and pts <= times[-1]:
                    raise SequenceError("帧时间戳不递增，无法安全生成图片序列。")
                times.append(pts)
                duration = fields.get("duration") or fields.get("pkt_duration")
                last = int(duration) if duration and duration.isdigit() else 0
    group.check()
    if process.returncode or not times or not time_base:
        raise SequenceError("未能读取成片帧时间戳。")
    if not last:
        num, den = map(int, time_base.split("/"))
        last = times[-1] - times[-2] if len(times) > 1 else max(1, round(den / num / info["fps"]))
    return time_base, times, last


def chunk(label, payload):
    return (struct.pack(">I", len(payload)) + label + payload
            + struct.pack(">I", zlib.crc32(label + payload)))


def read_png(stream, colour, width, height):
    # Older FFmpeg builds can write partial/contradictory metadata. Emit just
    # the colour description of the actual output RGB samples, before IDAT.
    signature = stream.read(8)
    if signature != b"\x89PNG\r\n\x1a\n":
        raise SequenceError("序列编码提前结束，请检查成片与可用空间后重试。")
    out = bytearray(signature)
    while True:
        size, tag = struct.unpack(">I4s", stream.read(8))
        payload = stream.read(size + 4)
        if len(payload) != size + 4:
            raise SequenceError("PNG 帧不完整，请重试。")
        if tag == b"IHDR":
            if struct.unpack(">IIBB", payload[:10]) != (width, height, colour["bit_depth"], 2):
                raise SequenceError("PNG 尺寸或颜色深度与预期不符。")
            out += struct.pack(">I4s", size, tag) + payload
            out += chunk(b"cICP", bytes(colour["cicp"]))
            if colour["transfer"] == "sRGB":
                out += chunk(b"sRGB", b"\x00")
        elif tag not in (b"sRGB", b"gAMA", b"cHRM", b"cICP", b"iCCP"):
            out += struct.pack(">I4s", size, tag) + payload
        if tag == b"IEND":
            return out


def filename(index):
    return f"frame-{index + 1:08d}.png"


def verify_cache(folder, count, group):
    # Untrusted checkpoint values never become filenames. A cancelled write
    # can leave an incomplete final line, which is intentionally ignored.
    journal = owned_path(folder, "checksums.txt")
    cached = {}
    if journal.is_file():
        with journal.open("rb") as records:
            for raw in records:
                group.check()
                try:
                    number, digest = raw.split()
                    idx = int(number)
                    if 0 <= idx < count and len(digest) == 64:
                        cached[idx] = digest.decode("ascii")
                except ValueError:
                    continue
    for i, digest in list(cached.items()):
        group.check()
        photo = owned_path(folder, filename(i))
        if not photo.is_file() or digest_file(photo, check=group.check) != digest:
            del cached[i]
    return cached


def select_missing(missing):
    # Skip conversion and PNG encoding of verified frames. A heavily fragmented
    # cache falls back to a linear pass to bound the Windows command line.
    ranges = []
    for i in missing:
        if ranges and ranges[-1][1] + 1 == i:
            ranges[-1][1] = i
        else:
            ranges.append([i, i])
            if len(ranges) > 128:
                return ""
    return "select='" + "+".join(f"between(n,{lo},{hi})" for lo, hi in ranges) + "',"


@contextmanager
def staged_file(target):
    stage = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    path = Path(stage.name)
    try:
        with stage:
            yield stage
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)


def save_frame(folder, index, data):
    with staged_file(owned_path(folder, filename(index))) as stage:
        stage.write(data)


def convert(ffmpeg, source, info, colour, filters, folder, total, cached, group, update):
    missing = [i for i in range(total) if i not in cached]
    if not missing:
        return
    prefix = select_missing(missing) if cached else ""
    command = [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i", str(source),
               "-map", f"0:{info['video_index']}", "-vf", prefix + filters, "-fps_mode", "passthrough",
               "-c:v", "png", "-threads", "3", "-compression_level", "3", "-f", "image2pipe", "pipe:1"]
    # Replace an old journal instead of appending through a possible hard link.
    journal = owned_path(folder, "checksums.txt")
    with staged_file(journal) as fresh:
        for i, digest in cached.items():
            fresh.write(f"{i} {digest}\n".encode())
    with journal.open("ab") as records, tempfile.TemporaryFile() as errors:
        process = group.start(command, stdout=subprocess.PIPE, stderr=errors)
        try:
            for i in missing if prefix else range(total):
                group.check()
                frame = read_png(process.stdout, colour, info["w"], info["h"])
                if i in cached:
                    continue
                if len(cached) % 16 == 0 and shutil.disk_usage(folder).free < 64 * 1024**2 + len(frame):
                    raise SequenceError("可用磁盘空间不足，释放空间后可继续导出。")
                save_frame(folder, i, frame)
                cached[i] = hashlib.sha256(frame).hexdigest()
                records.write(f"{i} {cached[i]}\n".encode())
                records.flush()
                update(frames=len(cached))
            if process.stdout.read(1) or process.wait() != 0:
                raise SequenceError("序列编码失败或帧数不符，请检查成片后重试。")
        finally:
            process.stdout.close()


def export(source, expected, requested, group, update):
    source = Path(source)
    ffmpeg, ffprobe = nr_video.find_tool("ffmpeg"), nr_video.find_tool("ffprobe")
    if not ffmpeg or not ffprobe:
        raise SequenceError("缺少 FFmpeg 或 FFprobe，无法导出序列。")
    stamp = CheckpointDigests.stamp(source)
    digest = digest_file(source, check=group.check)
    if expected and digest != expected:
        raise SequenceError("成片校验失败，未生成序列。请重新处理原片。")
    info = nr_video.probe(ffprobe, str(source))
    colour, filters = colour_plan(info, requested)
    update(bit_depth=colour["bit_depth"], transfer=colour["transfer"], message="读取成片时间戳…")
    time_base, times, last = timeline(ffprobe, source, info, group)
    count = len(times)
    update(total=count, message="校验已有帧…")
    folder = owned_path(source.parent, f"sequence-v1-{colour['bit_depth']}-{digest[:16]}")
    folder.mkdir(exist_ok=True)
    cached = verify_cache(folder, count, group)
    update(reused=len(cached), frames=len(cached), message="导出 PNG 序列…")
    convert(ffmpeg, source, info, colour, filters, folder, count, cached, group, update)
    group.check()
    if len(cached) != count or CheckpointDigests.stamp(source) != stamp:
        raise SequenceError("成片发生变化或序列不完整，请重新核对。")
    entries = [dict(file=filename(i), pts=pts, duration=times[i + 1] - pts if i + 1 < count else last,
                    sha256=cached[i]) for i, pts in enumerate(times)]
    atomic_json(owned_path(folder, "manifest.json"), {
        "version": 1, "source_sha256": digest, "width": info["w"], "height": info["h"],
        "sample_aspect_ratio": info["sample_aspect_ratio"], "colour": colour,
        "time_base": time_base, "frame_count": count, "frames": entries})
    return folder


class _ZipSink:
    """A non-seekable ZIP64 sink drained once per block. No second disk copy."""

    def __init__(self):
        self.pending = bytearray()

    def write(self, data):
        self.pending.extend(data)
        return len(data)

    def flush(self):
        pass

    def take(self):
        data = bytes(self.pending)
        self.pending.clear()
        return data


def archive(folder, total):
    sink = _ZipSink()
    with zipfile.ZipFile(sink, "w") as bundle:
        for i in range(-1, total):
            name = "manifest.json" if i < 0 else filename(i)
            path = owned_path(folder, name)
            with path.open("rb") as src, bundle.open(name, "w", force_zip64=True) as dest:
                while data := src.read(1024 * 1024):
                    dest.write(data)
                    yield sink.take()
    yield sink.take()
