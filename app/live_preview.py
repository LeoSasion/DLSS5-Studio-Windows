"""Read a committed MP4 window without touching the append writer or making a proxy file."""
import asyncio
import json
import logging
import math
import os
import re
import struct
import subprocess
import threading
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path

import mp4_append as mp4
import studio_cache
from process_runner import ProcessGroup
from video_pipeline import sdr_proxy_filter, PREVIEW_NVDEC, PREVIEW_DOWNLOAD


WINDOW = 8
READERS = threading.BoundedSemaphore(2)
INVALID = (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError,
           struct.error, mp4.InvalidMP4)


def shared_reader(path):
    """Allow renaming the growing file to its final name while viewing on Windows."""
    if os.name != "nt":
        return path.open("rb")
    import ctypes
    from ctypes import wintypes as w
    import msvcrt

    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    create.restype = w.HANDLE
    handle = create(str(path), 0x80000000, 7, None, 3, 0, None)  # READ, SHARE_READ|WRITE|DELETE, OPEN_EXISTING
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        ctypes.windll.kernel32.CloseHandle(w.HANDLE(handle))
        raise
    return os.fdopen(fd, "rb")


@dataclass
class Snapshot:
    path: Path
    parts: list | None
    duration: float
    origin: float
    key: str

    @property
    def end(self):
        if self.parts is None:  # The finished MP4 already has a seekable index.
            return self.duration
        return self.parts[-1]["end"] if self.parts else 0


def finished(folder, job):
    """A sealed result and its cache copies remain seekable after checkpoint cleanup."""
    path = studio_cache.owned_path(folder, "result.mp4")
    stamp = path.stat()
    meta = job["comparison"]
    duration, origin, key = meta["duration"], job["actual_start"], meta["key"]
    mp4.require(Path(job["result_path"]) == path and job["result_stat"] == [stamp.st_size, stamp.st_mtime_ns])
    mp4.require(0 < duration < math.inf and 0 <= origin < math.inf and re.fullmatch("[a-f0-9]{64}", key))
    return Snapshot(path, None, duration, origin, key)


def snapshot(work, source_hash):
    """Only a contiguous, published prefix belongs on the live timeline. Never recover here."""
    with shared_reader(studio_cache.owned_path(work, "checkpoint.json")) as fp:
        payload = fp.read()
    # Release the Windows checkpoint handle before parsing large manifests.
    cp = json.loads(payload)
    if not (cp.get("stream") or {}).get("append"):
        return None
    key = cp["render_key"]
    mp4.require(re.fullmatch("[a-f0-9]{64}", key) and source_hash and cp["source"]["sha256"] == source_hash)
    duration, origin = cp["duration"], cp["source_start"]
    mp4.require(0 < duration < math.inf and 0 <= origin < math.inf)
    name = f"append-{key}.mp4"
    path = studio_cache.owned_path(work, name)
    result = Snapshot(path, [], duration, origin, key)
    if not cp["segments"]:
        return result
    if not path.is_file() and cp.get("sealed"):
        result.path = studio_cache.owned_path(work.parent, "result.mp4")
        mp4.require(result.path.stat().st_size == cp["sealed"]["bytes"])
    size = result.path.stat().st_size
    cursor = 0
    for i, part in enumerate(cp["segments"]):
        if not (part.get("completed") and part["index"] == i and part["path"] == name
                and part["offset"] == cursor and 0 < part["moov_offset"] < part["bytes"] - 8
                and cursor + part["bytes"] <= size and 0 < part["frames"] <= 1_000_000
                and part["start"] == result.end < part["end"] <= duration
                and re.fullmatch("[a-f0-9]{64}", part["sha256"])):
            break
        cursor += part["bytes"]
        result.parts.append(part)
    return result


def movie_header(source, parts):
    """Relocate just the selected video tables in front of the media for a forward-only pipe."""
    index = mp4.VideoIndex()
    base, start = parts[0]["offset"], parts[0]["start"]
    for part in parts:
        length = part["bytes"] - part["moov_offset"]
        mp4.require(8 < length <= 256 * 1024**2)
        source.seek(part["offset"] + part["moov_offset"])
        mp4.require(source.read(8) == struct.pack(">I4s", length, b"free"))
        index.add(source.read(length - 8), part["offset"] - base, dict(part, start=part["start"] - start))
    # The first local movie also indexes the entire film's audio and chapters.
    # Audio for comparison is taken from the original at the clip's actual PTS.
    index.movie = mp4.box(b"mvhd", mp4.child(index.movie, b"mvhd")) + mp4.box(b"trak", mp4.video_track(index.movie))
    duration = parts[-1]["end"] - start
    source.seek(0)
    length, kind = struct.unpack(">I4s", source.read(8))
    mp4.require(kind == b"ftyp" and 8 <= length <= 4096)
    ftyp = mp4.box(kind, source.read(length - 8))
    skip = length if not base else 0
    # co64 entries have fixed width, so relocation cannot change the header size.
    shift = len(ftyp) + len(index.finish(duration)) - skip
    index.offsets = [(n + shift,) for n, in index.offsets]
    source.seek(base + skip)
    return ftyp + index.finish(duration), sum(p["bytes"] for p in parts) - skip


def feed(source, pipe, header, left):
    try:
        with source, pipe:
            pipe.write(header)
            while left:
                block = source.read(min(left, 256 * 1024))
                if not block:
                    break
                pipe.write(block)
                left -= len(block)
    except OSError:
        # A normal short decode or a new seek closes FFmpeg's input early.
        pass


def command(ffmpeg, original, info, snap, parts, start, end, sound, *, nvdec=False):
    dar = info["display_aspect_ratio"].split(":")
    ratio = int(dar[0]) / int(dar[1])
    height = max(2, 2 * round(min(720, 1280 / ratio) / 2))
    width = max(2, 2 * round(min(1280, 720 * ratio) / 2))
    rate = max(1, min(30, round(info["fps"] or 24)))

    def filters(src):
        conversion = sdr_proxy_filter(src, rgb_input=src.get("matrix") == "gbr")
        download = PREVIEW_DOWNLOAD if nvdec else ""
        return ",".join(filter(None, (download, f"fps={rate}:start_time=0:eof_action=pass",
                                      f"scale={width}:{height}:flags=bicubic", "setsar=1", conversion,
                                      "format=yuv420p")))

    enhanced = dict(info, range="tv", matrix="bt2020nc" if info["matrix"] == "gbr" else info["matrix"])
    # hstack creates new frames and discards input primaries and transfer tags.
    graph = (f"[0:v:{info['video_ordinal']}]{filters(info)}[a];[1:v:0]{filters(enhanced)}[b];"
             "[a][b]hstack=shortest=1,setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv[out]")
    audio = (["-map", "0:a:0", "-af", "aresample=async=1:first_pts=0", "-c:a", "aac", "-ac", "2",
              "-ar", "48000", "-b:a", "128k"] if sound else ["-an"])
    # All stream parameters are present in our own moov. Probing a pipe reads
    # past the first keyframe and then tries to seek backwards on short seeks.
    seek = start if parts is None else start - parts[0]["start"]
    decode = PREVIEW_NVDEC if nvdec else ["-threads", "16"]
    enhanced_input = ([] if parts is None else ["-nofind_stream_info"]) + [
        *decode, "-f", "mov", "-i", str(snap.path) if parts is None else "pipe:0"]
    return [ffmpeg, "-nostdin", "-v", "error", "-filter_complex_threads", "8",
            "-ss", f"{max(0, snap.origin + start - 1e-6):.6f}", *decode, "-i", str(original),
            "-ss", f"{max(0, seek - 1e-6):.6f}", *enhanced_input, "-filter_complex", graph,
            "-map", "[out]", "-map_metadata", "-1", "-map_chapters", "-1", *audio, "-t", f"{end - start:.6f}", "-c:v", "libopenh264",
            "-threads:v", "4", "-b:v", "12M", "-allow_skip_frames", "0", "-g", str(max(1, rate // 2)),
            "-bf", "0", "-movflags", "+empty_moov+default_base_moof+frag_keyframe",
            "-frag_duration", "250000", "-flush_packets", "1", "-f", "mp4", "pipe:1"]


async def stream(path, parts, args, accelerated=None):
    # Retry before emitting any bytes. Concatenating another MP4 after a
    # partial response would corrupt the browser's active media timeline.
    if accelerated:
        started = False
        async with aclosing(_chunks(path, parts, accelerated, hardware=True)) as chunks:
            async for chunk in chunks:
                started = True
                yield chunk
        if started:
            return
    async with aclosing(_chunks(path, parts, args)) as chunks:
        async for chunk in chunks:
            yield chunk


async def _chunks(path, parts, args, *, hardware=False):
    """Bound both the input and output. A disconnected viewer owns no render processes."""
    # A seek is user-requested. A below-normal decoder can be starved by a render.
    group = ProcessGroup()
    try:
        writer = None
        if parts is None:
            proc = group.start(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        else:
            source = shared_reader(path)
            try:
                header, size = movie_header(source, parts)
                proc = group.start(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except BaseException:
                source.close()
                raise
            writer = threading.Thread(target=feed, args=(source, proc.stdin, header, size), daemon=True)
            writer.start()
        try:
            # A failed hardware decoder can still write an empty MP4 header.
            # A software seek through a long GOP may take longer under load.
            first = await asyncio.wait_for(asyncio.to_thread(proc.stdout.read, 4096), timeout=10 if hardware else 45)
            if not first or (hardware and len(first) < 4096):
                return
            yield first
            while chunk := await asyncio.wait_for(asyncio.to_thread(proc.stdout.read1, 65536), timeout=20):
                yield chunk
        finally:
            if proc.poll() is None:
                group.cancel()
            if writer:
                writer.join(timeout=1)
    except INVALID + (asyncio.TimeoutError,):
        # A fresh window can be requested after a rename, cleanup or bad index.
        # The client detects short media and never advances past a failed read.
        logging.info("Live preview interrupted", exc_info=True)
    finally:
        group.close()
