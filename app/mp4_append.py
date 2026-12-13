"""Append validated, flat FFmpeg MP4s and write one conventional movie index.

Only the first part contains the auxiliary tracks. Their data and indexes stay
at their original offsets. Each closed video GOP has its own media data box.
Keep local indexes as inert free boxes so recovery only needs the committed
byte ranges. No packet payload is read or copied when composing the last moov.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import struct


class InvalidMP4(RuntimeError):
    pass


def require(ok):
    if not ok:
        raise InvalidMP4("编码片段的 MP4 索引不兼容，无法安全追加。请使用独立分段模式。")


def u32(data, offset=0):
    return struct.unpack_from(">I", data, offset)[0]


def box(kind, payload):
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def children(data):
    offset = 0
    while offset < len(data):
        require(offset + 8 <= len(data))
        size, kind = struct.unpack_from(">I4s", data, offset)
        require(size >= 8 and offset + size <= len(data))
        yield kind, data[offset + 8:offset + size]
        offset += size


def child(data, *path):
    for kind in path:
        data = next((part for key, part in children(data) if key == kind), None)
        require(data is not None)
    return data


def video_track(movie):
    tracks = [t for k, t in children(movie) if k == b"trak" and child(t, b"mdia", b"hdlr")[8:12] == b"vide"]
    require(len(tracks) == 1)
    return tracks[0]


def inspect(path):
    """Only accept the layout emitted by our non-fragmented MP4 muxer."""
    length = path.stat().st_size
    with path.open("rb") as f:
        pos = 0
        seen = []
        while pos < length:
            f.seek(pos)
            head = f.read(8)
            require(len(head) == 8)
            size, kind = struct.unpack(">I4s", head)
            if size == 1 and kind == b"mdat":
                size = struct.unpack(">Q", f.read(8))[0]
            require(size >= 8 and pos + size <= length)
            seen.append(kind)
            if kind == b"moov":
                require(size <= 256 * 1024**2)
                index = pos, f.read(size - 8)
            pos += size
    require(seen[0] == b"ftyp" and seen[-1] == b"moov" and seen.count(b"moov") == 1
            and seen.count(b"mdat") == 1 and set(seen) <= {b"ftyp", b"free", b"mdat", b"moov"})
    return index


def versioned_time(header, pos):
    require(header[0] in (0, 1))
    return u32(header, pos + 8 * header[0])


def duration(header, value, *, track=False):
    # mvhd/mdhd have timescale after creation/modification. tkhd has track id + reserved.
    pos = 20 if track else 16
    if header[0]:
        return header[:pos + 8] + struct.pack(">Q", value) + header[pos + 16:]
    if value < 0xffffffff:
        return header[:pos] + struct.pack(">I", value) + header[pos + 4:]
    # Microsecond media time passes the 32-bit limit after about 72 minutes.
    return (b"\x01" + header[1:4] + struct.pack(">QQ", u32(header, 4), u32(header, 8))
            + header[12:pos] + struct.pack(">Q", value) + header[pos + 4:])


def rows(data, fmt):
    require(data[:4] == bytes(4))
    require(len(data) == 8 + u32(data, 4) * struct.calcsize(">" + fmt))
    return struct.iter_unpack(">" + fmt, data[8:])


def table(kind, fmt, values):
    pack = struct.Struct(">" + fmt).pack
    payload = bytearray(4)
    payload.extend(struct.pack(">I", len(values)))
    for row in values:
        payload.extend(pack(*row))
    return box(kind, payload)


def track_info(movie):
    video = video_track(movie)
    media = child(video, b"mdia")
    require(versioned_time(child(media, b"mdhd"), 12) == 1_000_000)
    edit = child(video, b"edts", b"elst")
    require(edit[:8] == struct.pack(">II", 0, 1) and edit[16:] == b"\0\1\0\0")
    lead = u32(edit, 12)
    entries = dict(children(child(media, b"minf", b"stbl")))
    desc = entries[b"stsd"]
    require(desc[:8] == struct.pack(">II", 0, 1))
    # Average/peak bitrate varies with each encode. Decoder configuration must not.
    config = desc[:4] + desc[12:94] + b"".join(
        box(k, v) for k, v in children(desc[94:]) if k != b"btrt" and not (k == b"pasp" and v == struct.pack(">II", 1, 1)))
    return lead, entries, config


class VideoIndex:
    def __init__(self):
        self.samples = self.chunks = 0
        self.sizes = bytearray()
        self.deltas, self.offsets, self.composition, self.sync, self.chunk_map = [], [], [], [], []
        self.elapsed = 0
        self.movie = self.config = self.description = None

    def add(self, movie, base, part):
        lead, entries, config = track_info(movie)
        count = part["frames"]
        if self.movie is None:
            self.movie, self.config, self.lead = movie, config, lead
            self.description = entries[b"stsd"]
        require(config == self.config)
        # DTS of the first packet is shifted by the track's edit list.
        target = round(part["start"] * 1_000_000) + self.lead - lead
        if self.deltas:
            self.adjust_last(target)
        require(self.elapsed == target)
        timing = list(rows(entries[b"stts"], "II"))
        require(sum(n for n, _ in timing) == count)
        self.elapsed += sum(n * d for n, d in timing)
        self.deltas.extend(timing)
        ctts = list(rows(entries[b"ctts"], "II")) if b"ctts" in entries else [(count, 0)]
        require(sum(n for n, _ in ctts) == count)
        self.composition.extend(ctts)
        keys = rows(entries[b"stss"], "I") if b"stss" in entries else [(n + 1,) for n in range(count)]
        self.sync.extend((self.samples + n,) for n, in keys)
        sizes = entries[b"stsz"]
        require(u32(sizes, 8) == count)
        fixed = u32(sizes, 4)
        self.sizes.extend(sizes[4:8] * count if fixed else sizes[12:])
        self.samples += count
        require(len(self.sizes) == 4 * self.samples)
        for first, amount, desc in rows(entries[b"stsc"], "III"):
            require(desc == 1)
            self.chunk_map.append((first + self.chunks, amount, desc))
        offsets = rows(entries[b"stco"], "I") if b"stco" in entries else rows(entries[b"co64"], "Q")
        self.offsets.extend((n + base,) for n, in offsets)
        self.chunks = len(self.offsets)

    def adjust_last(self, target):
        if self.elapsed != target:
            count, delta = self.deltas.pop()
            corrected = delta + target - self.elapsed
            require(0 < corrected <= 0xffffffff)
            if count > 1:
                self.deltas.append((count - 1, delta))
            self.deltas.append((1, corrected))
            self.elapsed = target

    def finish(self, seconds):
        us = round(seconds * 1_000_000)
        self.adjust_last(us)
        ticks = round(seconds * versioned_time(child(self.movie, b"mvhd"), 12))
        stbl = (box(b"stsd", self.description) + table(b"stts", "II", self.deltas)
                + table(b"stss", "I", self.sync) + table(b"ctts", "II", self.composition)
                + table(b"stsc", "III", self.chunk_map)
                + box(b"stsz", struct.pack(">III", 0, 0, self.samples) + self.sizes)
                + table(b"co64", "Q", self.offsets))
        def update(data, changes):
            return b"".join(box(k, changes[k](v) if k in changes else v) for k, v in children(data))
        def media(data):
            return update(data, {b"mdhd": lambda v: duration(v, us),
                                 b"minf": lambda v: update(v, {b"stbl": lambda _: stbl})})
        def track(data):
            if child(data, b"mdia", b"hdlr")[8:12] != b"vide":
                return data
            edit = struct.pack(">IIIiI", 0, 1, ticks, self.lead, 65536)
            return update(data, {b"tkhd": lambda v: duration(v, ticks, track=True), b"mdia": media,
                                 b"edts": lambda _: box(b"elst", edit)})
        return box(b"moov", update(self.movie, {b"mvhd": lambda v: duration(v, ticks), b"trak": track}))


def check_file(path):
    info = path.lstat()
    if path.is_symlink() or path.resolve() != path or not path.is_file() or info.st_nlink != 1:
        raise InvalidMP4("追加写入需要任务目录内的独立文件。")


def read_range(source, length, whole=None):
    digest = hashlib.sha256()
    while length:
        block = source.read(min(length, 2**20))
        if not block:
            return None
        digest.update(block)
        if whole is not None:
            whole.update(block)
        length -= len(block)
    return digest.hexdigest()


class AppendFile:
    def __init__(self, work, key):
        self.path = work / f"append-{key}.mp4"
        self.end = 0
        self.index = VideoIndex()
        self.whole = hashlib.sha256()

    def recover(self, segments, progress=None):
        """Authenticate the contiguous prefix. Never trust a length from JSON alone."""
        if not self.path.exists():
            return []
        check_file(self.path)
        valid = []
        with self.path.open("r+b") as source:
            for i, part in enumerate(segments):
                if (part.get("index") != i or part.get("offset") != self.end or part.get("path") != self.path.name
                        or not part.get("completed") or not isinstance(part.get("bytes"), int) or part["bytes"] <= 0):
                    break
                length = part["bytes"]
                source.seek(self.end)
                total = self.whole.copy()
                if read_range(source, length, total) != part.get("sha256"):
                    break
                local = part.get("moov_offset", -1)
                require(0 < local < length - 8 and length - local <= 256 * 1024**2)
                source.seek(self.end + local)
                require(source.read(8) == struct.pack(">I4s", length - local, b"free"))
                self.index.add(source.read(length - local - 8), self.end, part)
                self.end += length
                self.whole = total
                valid.append(part)
                if progress:
                    progress(self.end)
            if os.fstat(source.fileno()).st_size > self.end:
                source.truncate(self.end)
                source.flush()
                os.fsync(source.fileno())
        return valid

    def append(self, source, part):
        check_file(source)
        offset, movie = inspect(source)
        self.index.add(movie, self.end, part)
        # Hide the old per-part moov (and duplicate ftyp) without shifting media.
        with source.open("r+b") as f:
            if self.end:
                f.seek(4)
                f.write(b"free")
            f.seek(offset + 4)
            f.write(b"free")
            f.flush()
            length = f.seek(0, 2)
            digest = hashlib.sha256()
            f.seek(0)
            if self.end:
                check_file(self.path)
                with self.path.open("r+b") as out:
                    require(out.seek(0, 2) == self.end)
                    while data := f.read(2**20):
                        digest.update(data)
                        self.whole.update(data)
                        out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                value = digest.hexdigest()
            else:
                value = read_range(f, length, self.whole)
                os.fsync(f.fileno())
        if not self.end:
            source.replace(self.path)
        else:
            source.unlink()
        part.update(path=self.path.name, offset=self.end, bytes=length, moov_offset=offset, sha256=value)
        self.end += length

    def finish(self, seconds):
        trailer = self.index.finish(seconds)
        check_file(self.path)
        with self.path.open("r+b") as out:
            require(out.seek(0, 2) == self.end)
            out.write(trailer)
            out.flush()
            os.fsync(out.fileno())
        self.whole.update(trailer)
        return len(trailer)
