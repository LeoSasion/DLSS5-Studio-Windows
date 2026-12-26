"""Real bundled-FFmpeg coverage of precision, PTS, media and checkpoint reuse."""
from contextlib import redirect_stdout
import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import struct
import sys
import tempfile
import threading
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import nr_video
import live_preview
import render_engine
import studio_cache
from studio_cache import clone_work
import video_pipeline
from video_pipeline import PAUSED, run_pipeline, source_timeline, resolve_seam, digest, timeline_payload, read_timeline_cache, atomic_json
from video_quality import analyze, global_shift
from process_runner import ProcessGroup, RenderCancelled


def hdr_metadata_fixture(data):
    """Add known HDR mastering/CLL EBML to a tiny test file, without an encoder SDK.

    Rebuild enclosing sizes and omit offset indexes/CRCs so the synthetic fixture
    remains independently readable. This does not participate in product export.
    """
    def elements(blob):
        pos=0
        while pos<len(blob):
            begin=pos
            count=next(n for n in range(1,5) if blob[pos]&(1<<(8-n)))
            key=int.from_bytes(blob[pos:pos+count],"big");pos+=count
            count=next(n for n in range(1,9) if blob[pos]&(1<<(8-n)))
            size=int.from_bytes(blob[pos:pos+count],"big")&((1<<(7*count))-1);pos+=count
            end=min(len(blob),pos+size)
            yield key,blob[pos:end],blob[begin:end]
            pos=end
    def element(key,payload):
        encoded=key.to_bytes((key.bit_length()+7)//8,"big")
        count=next(n for n in range(1,9) if len(payload)<(1<<(7*n))-1)
        return encoded+((1<<(7*count))|len(payload)).to_bytes(count,"big")+payload
    mastering=b"".join(element(key,struct.pack(">d",value)) for key,value in
        [(0x55D1,.708),(0x55D2,.292),(0x55D3,.170),(0x55D4,.797),(0x55D5,.131),
         (0x55D6,.046),(0x55D7,.3127),(0x55D8,.3290),(0x55D9,1000),(0x55DA,.005)])
    def rebuild(blob):
        result=b""
        for key,payload,raw in elements(blob):
            if key in {0xBF,0x114D9B74,0x1C53BB6B}:continue
            if key in {0x18538067,0x1654AE6B,0xAE,0xE0}:result+=element(key,rebuild(payload))
            elif key==0x55B0:
                result+=element(key,payload+element(0x55D0,mastering)+element(0x55BC,(1000).to_bytes(2,"big"))+element(0x55BD,(400).to_bytes(2,"big")))
            else:result+=raw
        return result
    return rebuild(data)


class VideoPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="dlss-video-contract-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.ffmpeg, self.ffprobe = nr_video.find_tool("ffmpeg"), nr_video.find_tool("ffprobe")
        self.engine = self.root / "identity.py"
        self.calls = self.root / "calls.txt"
        self.engine.write_text("import sys,json\nfrom pathlib import Path\n"
            f"p=Path({str(self.calls)!r});p.write_text(p.read_text()+'1' if p.exists() else '1')\n"
            "total=0\nwhile True:\n b=sys.stdin.buffer.read(262144)\n if not b:break\n total+=len(b)\n sys.stdout.buffer.write(b)\n"
            "w,h=map(int,sys.argv[sys.argv.index('--nr-in')+1].split('x'))\n"
            "depth=8 if sys.argv[sys.argv.index('--nr-pixel-format')+1]=='rgba64le' else 4\n"
            "print('NRMETRIC '+json.dumps({'frames':total//(w*h*depth),'cached_nr_frames':0,'stage_ms':{'nr':1.0}}),file=sys.stderr)\n",
            encoding="utf-8")

    def command(self, arguments):
        result = subprocess.run([self.ffmpeg, "-y", "-v", "error", *map(str, arguments)],
                                capture_output=True, timeout=60, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def info(self, path):
        return json.loads(subprocess.check_output([self.ffprobe,"-v","error","-show_streams","-show_format","-of","json",str(path)],
                          creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)))

    def args(self, source, output, *extra):
        return nr_video.build_parser().parse_args(["--in",str(source),"--out",str(output),"--exe",str(self.engine),
            "--codec","ffv1","--work-dir",str(self.root/"work"),"--segment-seconds","1","--warmup-frames","3",
            "--render-key","fixture-render","--nr-cache-key","fixture-model","--resume",*extra])

    def run_video(self, args):
        with redirect_stdout(io.StringIO()):
            return run_pipeline(args)

    def rolling_fixture(self, *extra):
        source = self.root / "source.mkv"
        self.command(["-f", "lavfi", "-i", "testsrc2=s=160x96:r=8:d=3.5",
                      "-f", "lavfi", "-i", "sine=frequency=370:duration=3.5",
                      "-c:v", "ffv1", "-c:a", "aac", source])
        # Exercise real FFmpeg H.264 encoding and muxing on CPU-only CI.
        # Hardware codec and HDR signalling are covered in the opt-in GPU suite.
        real = nr_video.video_args
        def cpu(codec, *rest):
            return real("h264_cpu" if codec == "h264_nvenc" else codec, *rest)
        mock = patch.object(nr_video, "video_args", side_effect=cpu)
        mock.start()
        self.addCleanup(mock.stop)
        return self.args(source, self.root/"delivery.mp4", "--codec", "h264_nvenc", "--bit-depth", "8",
                         "--checkpoint-mode", "stream", *extra)

    def rolling_manifest(self):
        return json.loads((self.root/"work/checkpoint.json").read_text(encoding="utf-8"))

    def test_stream_pause_then_remux_has_one_live_tail_and_no_lossless_movie(self):
        args = self.rolling_fixture()
        pause = self.root / "pause"
        args.pause_file = str(pause)
        render = video_pipeline.render_segment
        def stop(*a, **kw):
            part = render(*a, **kw)
            if part["index"] == 1:
                pause.touch()
            return part
        with patch.object(video_pipeline, "render_segment", side_effect=stop):
            self.assertEqual(self.run_video(args), PAUSED)
        work = self.root/"work"
        paused = self.rolling_manifest()
        self.assertEqual(len(paused["segments"]), 2)
        self.assertNotIn("raw_path", paused["segments"][0])
        self.assertEqual([p.name for p in work.glob("*.nut")], ["tail-000001.nut"])
        self.assertFalse(Path(args.out).exists())
        pause.unlink()
        with patch.object(video_pipeline, "encode_with_progress", wraps=video_pipeline.encode_with_progress) as mux:
            self.assertEqual(self.run_video(args), 0)
        command = mux.call_args.args[0]
        self.assertEqual(command[command.index("-c:v")+1], "copy")
        self.assertNotIn("-filter_complex", command)
        complete = self.rolling_manifest()
        self.assertEqual(complete["metrics"]["reused_frames"], 16)
        self.assertEqual(complete["metrics"]["checkpoint_mode"], "stream")
        self.assertEqual(len(self.calls.read_text()), 4)
        self.assertFalse(list(work.glob("*.nut")))
        self.assertFalse(list(work.glob("*.partial.*")))
        self.assertFalse((work/"nr").exists())
        self.assertEqual(len(list(work.glob("encoded-*.mp4"))), 4)
        self.assertEqual([s["codec_name"] for s in self.info(args.out)["streams"]], ["h264", "aac"])
        self.assertEqual(int(video_pipeline.probe_checkpoint(self.ffprobe, args.out)["nb_read_frames"]), 28)
        self.assertFalse(clone_work(work, self.root/"mismatch", "fixture-render", allow_encoded=False))

    def test_stream_out_of_space_preserves_last_commit_and_reclaims_interrupted_files(self):
        args = self.rolling_fixture()
        work = self.root / "work"
        render = video_pipeline.render_segment
        def full(*a, **kw):
            if a[3]["index"] == 2:
                raise RuntimeError("Error writing trailer: No space left on device")
            return render(*a, **kw)
        with patch.object(video_pipeline, "render_segment", side_effect=full), redirect_stdout(io.StringIO()) as log:
            self.assertEqual(run_pipeline(args), PAUSED)
            self.assertIn('"reason":"disk_space"', log.getvalue())
        paused = self.rolling_manifest()
        self.assertEqual(len(paused["segments"]), 2)
        # Simulate a killed retry and a previous tail that couldn't be removed.
        interrupted = [work/"encoded-000002.partial.mp4", work/"segment-000002-1.partial.nut", work/"tail-000000.nut"]
        for path in interrupted:
            path.write_bytes(b"partial")
        paused["segments"][0]["raw_sha256"] = paused["segments"][1]["seam_source_sha256"] = digest(interrupted[-1])
        atomic_json(work/"checkpoint.json", paused)
        preflight = video_pipeline.require_render_space
        def check_space(*a, **kw):
            self.assertFalse(any(p.exists() for p in interrupted))
            preflight(*a, **kw)
        with patch.object(video_pipeline, "require_render_space", side_effect=check_space):
            self.assertEqual(self.run_video(args), 0)
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 16)
        self.assertFalse(list(work.glob("*.nut")))

    def test_stream_damage_recovers_only_one_retired_tail_and_damaged_picture(self):
        args = self.rolling_fixture()
        self.assertEqual(self.run_video(args), 0)
        cp = self.rolling_manifest()
        first = cp["segments"][0]
        damaged = self.root/"work"/cp["segments"][2]["path"]
        damaged.write_bytes(b"truncated")
        self.assertEqual(self.run_video(args), 0)
        after = self.rolling_manifest()
        self.assertEqual(after["metrics"]["restored_tails"], 1)
        self.assertEqual(after["metrics"]["engine_stage_ms"]["nr"], len(self.calls.read_text()) - len(cp["segments"]))
        self.assertEqual(after["segments"][0]["sha256"], first["sha256"])
        self.assertGreaterEqual(after["metrics"]["reused_frames"], 16)
        self.assertEqual(digest(damaged), after["segments"][2]["sha256"])
        self.assertFalse(list((self.root/"work").glob("*.nut")))
        self.assertEqual(self.run_video(args), 0)
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 28)

    def test_stream_reuses_audio_changes_but_never_crosses_encoder_settings(self):
        args = self.rolling_fixture()
        self.assertEqual(self.run_video(args), 0)
        args.audio = "none"
        self.assertEqual(self.run_video(args), 0)
        self.assertEqual(len(self.info(args.out)["streams"]), 1)
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 28)
        args.bitrate = 2200
        self.assertEqual(self.run_video(args), 0)
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 0)
        self.assertEqual(len(self.calls.read_text()), 8)

    def test_stream_mux_interruption_does_not_replace_old_output(self):
        args = self.rolling_fixture()
        target = Path(args.out)
        target.write_bytes(b"existing export")
        with patch.object(video_pipeline, "encode_with_progress", side_effect=video_pipeline.EncodePaused()):
            self.assertEqual(self.run_video(args), PAUSED)
        self.assertEqual(target.read_bytes(), b"existing export")
        self.assertEqual(len(self.rolling_manifest()["segments"]), 4)
        self.assertEqual(self.run_video(args), 0)
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 28)
        self.assertEqual(len(self.calls.read_text()), 4)

    def test_stream_failed_validation_leaves_no_bad_segment(self):
        args = self.rolling_fixture()
        validate = video_pipeline.validate_stream
        def fail_second(ffprobe, path, *argv, **kwargs):
            if path.name.startswith("encoded-000001"):
                raise RuntimeError("invalid packet")
            return validate(ffprobe, path, *argv, **kwargs)
        with patch.object(video_pipeline, "validate_stream", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "invalid packet"):
                self.run_video(args)
        work = self.root/"work"
        self.assertEqual(len(self.rolling_manifest()["segments"]), 1)
        self.assertTrue((work/"tail-000000.nut").exists())
        self.assertFalse(list(work.glob("*.partial.*")))
        self.assertFalse((work/"encoded-000001.mp4").exists())
        self.assertFalse(Path(args.out).exists())
        self.assertEqual(self.run_video(args), 0)
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 8)

    def test_stream_auto_fallback_is_sticky_and_keeps_color_validation(self):
        args = self.rolling_fixture()
        args.checkpoint_mode = "auto"
        profile = video_pipeline.stream_profile
        def force_profile(settings, *rest):
            explicit = SimpleNamespace(**vars(settings))
            explicit.checkpoint_mode = "stream"
            return profile(explicit, *rest)
        with patch.object(video_pipeline, "stream_profile", side_effect=force_profile), \
                patch.object(video_pipeline, "validate_stream", side_effect=RuntimeError("incompatible signal")) as probe, \
                patch("sys.stderr"):
            self.assertEqual(self.run_video(args), 0)
            self.assertNotIn("stream", self.rolling_manifest())
            self.assertIn("stream_fallback_key", self.rolling_manifest())
            self.assertEqual(self.run_video(args), 0)
            self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 28)
            self.assertEqual(probe.call_count, 1)

    def append_fixture(self, *extra):
        args = self.rolling_fixture(*extra)
        args.checkpoint_mode = "append"
        args.out = str(self.root/"result.mp4")
        return args

    def pause_append(self, args, index):
        pause = self.root/"pause"
        args.pause_file = str(pause)
        commit = video_pipeline.commit_segment
        def done(*a):
            commit(*a)
            if len(a[2]) == index:
                pause.touch()
        with patch.object(video_pipeline, "commit_segment", side_effect=done):
            self.assertEqual(self.run_video(args), PAUSED)
        pause.unlink()
        cp = self.rolling_manifest()
        self.assertEqual(len(cp["segments"]), index)
        stage = self.root/"work"/cp["segments"][0]["path"]
        self.assertEqual(stage.stat().st_size, sum(s["bytes"] for s in cp["segments"]))
        return stage

    def test_failed_flow_discards_only_uncommitted_segment_then_resumes(self):
        args = self.append_fixture()
        # Simulate a driver failure after a partial second segment was written.
        with self.engine.open("a", encoding="utf-8") as script:
            script.write("if len(p.read_text())==2:\n print('NVOFA execute failed (status 5)',file=sys.stderr)\n sys.exit(1)\n")
        log = io.StringIO()
        with redirect_stdout(log):
            self.assertEqual(run_pipeline(args), PAUSED)
        self.assertIn("光流计算中断", log.getvalue())
        cp = self.rolling_manifest()
        self.assertEqual(len(cp["segments"]), 1)
        first = cp["segments"][0]
        self.assertEqual((self.root / "work" / first["path"]).stat().st_size, first["bytes"])
        self.assertFalse(Path(args.out).exists())
        self.assertEqual(self.run_video(args), 0)
        resumed = self.rolling_manifest()
        self.assertEqual(resumed["segments"][0]["sha256"], first["sha256"])
        self.assertEqual(resumed["metrics"]["reused_frames"], first["frames"])
        self.assertEqual(len(resumed["segments"]) + 1, len(self.calls.read_text()))

    def test_append_preserves_file_identity_audio_and_coverage_after_restart(self):
        args = self.append_fixture()
        work = self.root/"work"
        old = Path(args.out)
        old.write_bytes(b"old export")
        stage = self.pause_append(args, 2)
        self.assertEqual(old.read_bytes(), b"old export")
        self.assertEqual(len(studio_cache.checkpoint_coverage(work)["ranges"]), 2)
        self.assertFalse(clone_work(work, self.root/"another", "fixture-render"))
        inode = stage.stat().st_ino
        with stage.open("ab") as f:
            f.write(b"uncommitted MP4 payload" * 1000)
        orphan = work / "tail-000002.nut"
        orphan.write_bytes(b"uncommitted seam")
        preflight = video_pipeline.require_render_space
        def verify(*a, **kw):
            if a[1]["index"] == 2:
                self.assertFalse(orphan.exists())
                self.assertTrue((work / "tail-000001.nut").is_file())
            preflight(*a, **kw)
        with patch.object(video_pipeline, "export_video", side_effect=AssertionError("no full remux")), \
                patch.object(video_pipeline, "require_render_space", side_effect=verify):
            self.assertEqual(self.run_video(args), 0)
        cp = self.rolling_manifest()
        self.assertEqual(cp["metrics"]["reused_frames"], 16)
        self.assertEqual(cp["sealed"]["sha256"], digest(old))
        self.assertEqual(old.stat().st_ino, inode)
        self.assertEqual(len(studio_cache.checkpoint_coverage(work)["ranges"]), 4)
        self.assertFalse(list(work.glob("*.mp4")) + list(work.glob("*.nut")))
        self.assertEqual([s["codec_name"] for s in self.info(old)["streams"]], ["h264", "aac"])
        self.assertEqual(int(video_pipeline.probe_checkpoint(self.ffprobe, old)["nb_read_frames"]), 28)
        with patch.object(video_pipeline, "render_segment", side_effect=AssertionError("already sealed")):
            self.assertEqual(self.run_video(args), 0)
        self.assertEqual(len(self.calls.read_text()), 4)

    def test_live_playback_only_reads_committed_bytes_and_allows_publication(self):
        args = self.append_fixture()
        stage = self.pause_append(args, 2)
        work = stage.parent
        original = self.rolling_manifest()
        source = original["source"]["sha256"]
        snap = live_preview.snapshot(work, source)
        self.assertEqual(snap.end, original["segments"][1]["end"])
        with stage.open("ab") as f:
            f.write(b"uncommitted bytes" * 1000)
        before = digest(stage)
        with live_preview.shared_reader(stage) as reader:
            header, size = live_preview.movie_header(reader, snap.parts)
            self.assertEqual(reader.tell() + size, sum(p["bytes"] for p in snap.parts))
            self.assertIn(b"moov", header)
            self.assertNotIn(b"soun", header)
            self.assertEqual(digest(stage), before)
            self.assertEqual(self.run_video(args), 0)
            self.assertEqual(os.fstat(reader.fileno()).st_ino, Path(args.out).stat().st_ino)
        sealed = live_preview.snapshot(work, source)
        self.assertEqual(sealed.end, sealed.duration)
        self.assertEqual(sealed.path, Path(args.out))
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 16)

    def test_live_mismatched_source_gap_and_corrupt_header_fail_closed(self):
        args = self.append_fixture()
        stage = self.pause_append(args, 2)
        cp = self.rolling_manifest()
        source = cp["source"]["sha256"]
        with self.assertRaises(live_preview.mp4.InvalidMP4):
            live_preview.snapshot(stage.parent, "wrong")
        for key, bad in (("path", "../result.mp4"), ("offset", 0), ("completed", False),
                         ("start", 0), ("bytes", 10**10), ("sha256", "")):
            broken = [cp["segments"][0], dict(cp["segments"][1], **{key: bad})]
            atomic_json(stage.parent/"checkpoint.json", dict(cp, segments=broken))
            self.assertEqual(len(live_preview.snapshot(stage.parent, source).parts), 1)
        with stage.open("r+b") as f:
            f.seek(cp["segments"][0]["moov_offset"] + 4)
            f.write(b"oops")
        with live_preview.shared_reader(stage) as reader, self.assertRaises(live_preview.mp4.InvalidMP4):
            live_preview.movie_header(reader, cp["segments"])
        atomic_json(stage.parent/"checkpoint.json", dict(cp, stream={}))
        self.assertIsNone(live_preview.snapshot(stage.parent, source))

    def test_live_api_seek_in_clip_across_parts_is_decodable_and_leaves_no_files(self):
        from fastapi.testclient import TestClient
        import studio_server as server
        args = self.append_fixture("--start", "0.3")
        stage = self.pause_append(args, 3)
        cp = self.rolling_manifest()
        stamp = Path(args.inp).stat()
        asset = dict(path=args.inp, kind="video", fps=8, source_sha256=cp["source"]["sha256"],
                     fingerprint_stat=[stamp.st_size, stamp.st_mtime_ns], audio_codecs=["aac"])
        jid = self.root.name
        job = dict(asset_id="a", status="paused", resume_supported=True)
        route = f"/api/jobs/{jid}/live"
        before = {p.name: digest(p) for p in stage.parent.iterdir() if p.is_file()}
        with patch.object(server, "OUTPUTS", self.root.parent), patch.object(server, "assets", {"a": asset}), \
                patch.object(server, "jobs", {jid: job}):
            client = TestClient(server.api)
            state = client.get(route).json()
            self.assertEqual(state["origin"], cp["actual_start"])
            self.assertGreaterEqual(state["origin"], .3)
            self.assertEqual(state["available"], cp["segments"][-1]["end"])
            def request(start, version=state["version"]):
                return client.get(route + "/window", params=dict(version=version, start=start))
            self.assertEqual(request(0, "stale").status_code, 409)
            for invalid in (-1, "nan", state["available"], state["duration"] + 5):
                self.assertEqual(request(invalid).status_code, 416)
            for start in (.75, 1.25):
                result = request(start)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.headers["cache-control"], "no-store")
                self.assertAlmostEqual(float(result.headers["x-preview-end"]), state["available"])
                data = subprocess.run([self.ffprobe, "-v", "error", "-count_frames", "-show_streams", "-of", "json", "pipe:0"],
                                      input=result.content, capture_output=True, check=True, timeout=20,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                video, audio = json.loads(data.stdout)["streams"]
                self.assertEqual((video["codec_name"], audio["codec_name"]), ("h264", "aac"))
                self.assertEqual([video.get(field) for field in
                                  ("color_space", "color_primaries", "color_transfer", "color_range")],
                                 ["bt709", "bt709", "bt709", "tv"])
                self.assertAlmostEqual(int(video["nb_read_frames"]), (state["available"] - start) * 8, delta=1)
                self.assertAlmostEqual(video["width"] / video["height"], 2 * 160 / 96, places=2)
            asset["fingerprint_stat"] = None
            self.assertEqual(request(0).status_code, 409)
        self.assertEqual(before, {p.name: digest(p) for p in stage.parent.iterdir() if p.is_file()})

    def test_live_hdr_decoder_falls_back_without_mixing_mp4_headers(self):
        info = dict(trc="smpte2084", pix_fmt="yuv420p10le", video_codec="hevc", w=3840, h=2160)
        self.assertTrue(video_pipeline.prefer_preview_nvdec(info, window=True))
        for changes in (dict(rotation=90), dict(pix_fmt="yuv422p10le"), dict(trc="bt709")):
            self.assertFalse(video_pipeline.prefer_preview_nvdec(dict(info, **changes), window=True))

        def send(text, n):
            return [sys.executable, "-c", f"import sys;sys.stdout.buffer.write(b'{text}'*{n})"]

        async def read(n):
            chunks = live_preview.stream(None, None, send("software", 2), send("cuda", n))
            return b"".join([chunk async for chunk in chunks])

        self.assertEqual(asyncio.run(read(20)), b"software" * 2)
        self.assertEqual(asyncio.run(read(1500)), b"cuda" * 1500)

    def test_finished_clip_seeks_without_checkpoint_or_another_copy(self):
        from fastapi.testclient import TestClient
        import studio_server as server
        args = self.append_fixture("--start", "0.3")
        self.assertEqual(self.run_video(args), 0)
        cp = self.rolling_manifest()
        master = Path(args.out)
        original = digest(master)
        def stamp(path):
            stat = Path(path).stat()
            return [stat.st_size, stat.st_mtime_ns]
        jid = self.root.name
        job = dict(status="done", asset_id="a", resume_supported=True, result_path=args.out,
                   result_stat=stamp(master), actual_start=cp["actual_start"],
                   comparison={"key":cp["render_key"], "duration":cp["duration"]})
        asset = dict(kind="video", path=args.inp, fps=8, audio_codecs=["aac"], fingerprint_stat=stamp(args.inp))
        route = f"/api/jobs/{jid}/live"
        (self.root/"work/checkpoint.json").unlink()
        before = set(self.root.rglob("*"))
        with patch.object(server, "OUTPUTS", self.root.parent), patch.object(server, "assets", {"a":asset}), \
                patch.object(server, "jobs", {jid:job}):
            client = TestClient(server.api)
            self.addCleanup(client.close)
            state = client.get(route).json()
            self.assertEqual(state["available"], cp["duration"])
            self.assertEqual(state["origin"], cp["actual_start"])
            for pos in (0, .75, state["duration"] - 1):
                r = client.get(route + "/window", params={"version":state["version"], "start":pos})
                self.assertEqual(r.status_code, 200)
                result = subprocess.run([self.ffprobe, "-v", "error", "-count_frames", "-show_streams", "-of", "json", "pipe:0"],
                                        input=r.content, capture_output=True, check=True, timeout=20,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                video, audio = json.loads(result.stdout)["streams"]
                self.assertEqual((video["codec_name"], audio["codec_name"]), ("h264", "aac"))
                self.assertAlmostEqual(int(video["nb_read_frames"]), (state["duration"] - pos) * 8, delta=1)
            job["result_stat"][0] += 1
            self.assertEqual(client.get(route).json()["available"], 0)
        self.assertEqual(before, set(self.root.rglob("*")))
        self.assertEqual(digest(master), original)

    def test_append_truncated_part_recovers_prefix_and_missing_seam(self):
        args = self.append_fixture()
        stage = self.pause_append(args, 3)
        with stage.open("r+b") as f:
            f.truncate(stage.stat().st_size - 26)
        self.assertEqual(len(studio_cache.checkpoint_coverage(stage.parent)["ranges"]), 2)
        self.assertEqual(self.run_video(args), 0)
        cp = self.rolling_manifest()
        self.assertEqual(cp["metrics"]["reused_frames"], 16)
        self.assertEqual(cp["metrics"]["restored_tails"], 1)
        self.assertFalse(list(stage.parent.glob("*.nut")))
        self.assertEqual(digest(Path(args.out)), cp["sealed"]["sha256"])

    def test_append_interrupted_index_is_replaced_without_reencoding(self):
        args = self.append_fixture()
        Path(args.out).write_bytes(b"previous")
        real = video_pipeline.finish_append
        def interrupt(*a, **kw):
            real(*a, **kw)
            raise video_pipeline.EncodePaused
        with patch.object(video_pipeline, "finish_append", side_effect=interrupt):
            self.assertEqual(self.run_video(args), PAUSED)
        self.assertEqual(Path(args.out).read_bytes(), b"previous")
        with patch.object(video_pipeline, "render_segment", side_effect=AssertionError("no re-encode")):
            self.assertEqual(self.run_video(args), 0)
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 28)

    def test_append_index_uses_64_bit_offsets_and_duration_without_giant_fixtures(self):
        import mp4_append as mp4
        path = self.root / "tiny.mp4"
        self.command(["-f", "lavfi", "-i", "testsrc2=s=160x96:r=10:d=1", "-c:v", "libopenh264",
                      "-video_track_timescale", "1000000", path])
        _, movie = mp4.inspect(path)
        index = mp4.VideoIndex()
        base = 2**32 + 123
        index.add(movie, base, dict(start=0, frames=10))
        # Synthetic gap exercises a media clock beyond 2^32 microseconds.
        index.add(movie, 2 * base, dict(start=3000, frames=10))
        trailer = index.finish(5000)
        track = mp4.video_track(mp4.child(trailer, b"moov"))
        clock = mp4.child(track, b"mdia", b"mdhd")
        self.assertEqual(clock[0], 1)
        self.assertEqual(struct.unpack_from(">Q", clock, 24)[0], 5_000_000_000)
        offsets = mp4.child(track, b"mdia", b"minf", b"stbl", b"co64")
        actual = [n for n, in mp4.rows(offsets, "Q")]
        self.assertGreater(min(actual), base)
        self.assertGreater(max(actual), 2 * base)

    def test_append_out_of_space_during_index_and_stale_prefix(self):
        import errno
        args = self.append_fixture()
        stage = self.pause_append(args, 1)
        with patch.object(video_pipeline.mp4_append.AppendFile, "finish", side_effect=OSError(errno.ENOSPC, "full")), \
                redirect_stdout(io.StringIO()) as log:
            self.assertEqual(run_pipeline(args), PAUSED)
        self.assertIn('"reason":"disk_space"', log.getvalue())
        self.assertTrue(stage.exists())
        self.assertFalse(Path(args.out).exists())
        self.assertEqual(self.run_video(args), 0)
        self.assertEqual(self.rolling_manifest()["metrics"]["reused_frames"], 28)

    def test_append_renaming_failure_preserves_previous_delivery_and_sealed_stage(self):
        args = self.append_fixture()
        dest = Path(args.out)
        dest.write_bytes(b"previous")
        rename = Path.replace
        def busy(path, target):
            if Path(target) == dest:
                raise PermissionError("destination busy")
            return rename(path, target)
        with patch.object(Path, "replace", busy):
            self.assertEqual(self.run_video(args), PAUSED)
        stage = self.root/"work"/self.rolling_manifest()["segments"][0]["path"]
        self.assertEqual(digest(stage), self.rolling_manifest()["sealed"]["sha256"])
        self.assertEqual(dest.read_bytes(), b"previous")
        self.assertEqual(self.run_video(args), 0)
        self.assertEqual(len(self.calls.read_text()), 4)
        self.assertEqual(digest(dest), self.rolling_manifest()["sealed"]["sha256"])

    def test_append_rejects_other_containers_and_hard_linked_targets(self):
        args = self.append_fixture()
        args.out = str(self.root/"result.mov")
        with self.assertRaisesRegex(ValueError, "MP4"):
            self.run_video(args)
        args.out = str(self.root/"result.mp4")
        stage = self.pause_append(args, 1)
        other = self.root/"other.mp4"
        os.link(stage, other)
        original = digest(other)
        with self.assertRaisesRegex(RuntimeError, "独立文件"):
            self.run_video(args)
        self.assertEqual(digest(other), original)

    def test_hardware_segment_requires_all_decoded_timestamps(self):
        rows = b"0 1/1000\n40 1/1000\n"
        for data, error, matches in [(rows, b"", True), (rows, b"bad frame", False),
                                     (rows[:9], b"", False), (rows + rows, b"", False),
                                     (rows.replace(b"40", b"41"), b"", False),
                                     (rows.replace(b"40", b"N/A"), b"", False),
                                     (b"0 1/1000\n80 1/2000\n", b"", False)]:
            with patch.object(video_pipeline, "checked", return_value=SimpleNamespace(stdout=data, stderr=error)):
                self.assertEqual(video_pipeline.hardware_segment_matches("ffmpeg", "clip", [0, .04]), matches)

    def test_hardware_segment_fallback_still_validates_counts_and_packets(self):
        stream = dict(width=3840, height=2160, codec_name="hevc", pix_fmt="yuv420p10le", nb_read_frames="239")
        profile = dict(dimensions=[3840, 2160], codec="hevc_nvenc", pixel="p010le")
        probe = SimpleNamespace(stdout=json.dumps({"streams": [stream]}), stderr=b"")
        args = ("ffprobe", self.root/"segment.mp4", profile, {"trc":"bt709"}, list(range(240)))
        with patch.object(video_pipeline, "checked", side_effect=[subprocess.TimeoutExpired("ffmpeg", 90), probe]) as run:
            with self.assertRaisesRegex(RuntimeError, "帧数"):
                video_pipeline.validate_stream(*args, segment=True, ffmpeg="ffmpeg")
            self.assertIn("-count_frames", run.call_args.args[0])
        with patch.object(video_pipeline, "hardware_segment_matches", return_value=True), \
                patch.object(video_pipeline, "checked", side_effect=[probe, SimpleNamespace(stdout=b"0,K\n", stderr=b"")]) as run:
            with self.assertRaisesRegex(RuntimeError, "时间轴"):
                video_pipeline.validate_stream(*args, segment=True, ffmpeg="ffmpeg")
            self.assertNotIn("-count_frames", run.call_args_list[0].args[0])

    def test_hardware_timeline_requires_each_exact_timestamp(self):
        src = dict(video_codec="hevc", vfr=False, frames=240, w=3840, h=2160,
                   start_time=0, format_start_time=0, format_name="mov,mp4",
                   rate="24000/1001", video_index=1, stream_duration=10.01)
        rows = [f"{i * 1001} 1/24000\n".encode() for i in range(240)]

        def scan(data):
            with patch.object(subprocess, "Popen") as launch:
                p = launch.return_value.__enter__.return_value
                p.stdout = io.BytesIO(b"".join(data))
                p.wait.return_value = 0
                p.poll.return_value = 0
                result = video_pipeline.hardware_timeline(self.ffmpeg, "source.mp4", src)
                self.assertIn("0:1", launch.call_args.args[0])
                return result

        exact = scan(rows)
        self.assertEqual(exact["pts"], [round(i * 1001 / 24000, 6) for i in range(240)])
        self.assertEqual(exact["end"], 10.01)
        for bad in [rows[:-1], rows + [rows[-1]], rows[:1] + rows[:-1],
                    rows[:-1] + [b"239240 1/24000\n"], rows[:-1] + [b"239239 1/24001\n"],
                    [b"N/A 1/24000\n"]]:
            self.assertIsNone(scan(bad))

    def test_hardware_timeline_defers_on_incompatible_sources_or_tools(self):
        src = dict(video_codec="h264", vfr=False, frames=240, w=1920, h=1080, video_index=0,
                   start_time=0, format_start_time=0, format_name="mp4", rate="24", stream_duration=10)
        with patch.object(subprocess, "Popen", side_effect=OSError("unavailable")) as start:
            for change in [dict(vfr=True), dict(format_start_time=-0.01), dict(start_time=0.01),
                           dict(stream_duration=9.9), dict(format_name="matroska")]:
                self.assertIsNone(video_pipeline.hardware_timeline(self.ffmpeg, "source", {**src, **change}))
            start.assert_not_called()
            self.assertIsNone(video_pipeline.hardware_timeline(self.ffmpeg, "source", src))
            start.assert_called_once()

    @unittest.skipUnless(os.getenv("STUDIO_TEST_VIDEO_ENGINE"), "requires NVIDIA video decoding")
    def test_hardware_timeline_matches_reordered_frames(self):
        path = self.root / "reordered.mp4"
        self.command(["-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=24000/1001", "-frames:v", 240,
                      "-c:v", "h264_nvenc", "-bf", 3, path])
        src = nr_video.probe(self.ffprobe, str(path))
        self.assertEqual(video_pipeline.hardware_timeline(self.ffmpeg, path, src),
                         source_timeline(self.ffprobe, path, src, report=False))

    def test_seam_graph_drains_before_outgoing_tail(self):
        # A short outgoing tail must not make the encoder buffer a full segment.
        width, height, count, fade = 96, 64, 120, 6
        src = np.random.default_rng(10).integers(0, 65536, (count+fade,height,width,4), np.uint16)
        src.tofile(self.root/"in.raw")
        src[:fade].tofile(self.root/"old.raw")
        segment = dict(first=0, stop=count, frames=count, source_start=0)
        timeline = {"pts": [i / 24 for i in range(count)]}
        raw = ["-f","rawvideo","-s","96x64","-pix_fmt","rgba64le","-framerate","24"]
        feed = video_pipeline.prediction_tail(self.root/"seam.filter", "[0:v]null", count)
        graph = f"[0:v]trim=end_frame={count}[visible];" + video_pipeline.seam_graph(segment, {"raw_start":0,"frames":count}, timeline,
                                           "rgba64le", None, fade, "[visible]")
        self.command(["-filter_buffered_frames","36",*raw,"-i",self.root/"in.raw",
                      *raw,"-i",self.root/"old.raw","-filter_complex",graph,*feed,
                      "-map","[resolved]","-fps_mode","passthrough","-f","rawvideo",self.root/"main.raw",
                      "-map","[native]","-fps_mode","passthrough","-f","rawvideo",self.root/"tail.raw"])
        self.assertTrue((self.root/"main.raw").read_bytes() == src[:count].tobytes())
        self.assertTrue((self.root/"tail.raw").read_bytes() == src[count:].tobytes())

    def test_stream_vfr_clip_retains_each_presentation_time(self):
        args = self.rolling_fixture("--start", "0.2", "--duration", "2.5")
        source = self.root / "vfr.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=160x96:r=20:d=3","-vf","select='not(eq(mod(n,3),1))'",
                      "-fps_mode","passthrough","-c:v","ffv1",source])
        args.inp = str(source)
        original = source_timeline(self.ffprobe, source, nr_video.probe(self.ffprobe,str(source)))
        expected = [round(t-.25,6) for t in original["pts"] if .2 <= t < 2.7]
        for ext, mode in (("mp4", "stream"), ("mov", "stream"), ("mkv", "stream"), ("mp4", "append")):
            with self.subTest(container=ext, mode=mode):
                args.checkpoint_mode = mode
                args.out = str(self.root/("vfr-result." + ext))
                self.assertEqual(self.run_video(args), 0)
                times = source_timeline(self.ffprobe, args.out, nr_video.probe(self.ffprobe,args.out))
                self.assertEqual(times["pts"], expected)

    def test_stream_rejects_missing_hdr_and_warns_before_decode(self):
        profile = {"dimensions": [3840,2160], "pixel": "p010le", "codec": "hevc_nvenc", "hdr_options": ["-content_light","1000,400"]}
        src = {"trc":"smpte2084","matrix":"bt2020nc","primaries":"bt2020","w":3840,"h":2160}
        stream = dict(width=3840,height=2160,codec_name="hevc",pix_fmt="yuv420p10le",
                      color_space="bt2020nc",color_primaries="bt2020",color_transfer="smpte2084",nb_read_frames="2")
        probe = SimpleNamespace(stdout=json.dumps({"streams":[stream]}),stderr=b"")
        with patch.object(video_pipeline, "checked", return_value=probe), \
                patch.object(video_pipeline, "hdr_input_options", return_value=["-content_light","0,0"]):
            with self.assertRaisesRegex(RuntimeError, "HDR"):
                video_pipeline.validate_stream("ffprobe", self.root/"bad.mp4", profile, src, [0, .04], segment=True)
        part=dict(first=0,render_stop=246,frames=240)
        with patch.object(video_pipeline, "require_space") as disk:
            for mode in (True,False):
                video_pipeline.require_render_space(self.root,part,None,"rgba64le",(3840,2160),streaming=mode)
            self.assertLess(disk.call_args_list[0].args[1],disk.call_args_list[1].args[1]/2)

    def test_stream_eligibility_keeps_lossless_workflows_and_avoids_small_jobs(self):
        ok = video_pipeline.stream_supported
        for codec in ("hevc_nvenc", "av1_nvenc", "h264_nvenc"):
            self.assertTrue(ok(codec,"mp4","preserve",False,"bt709"))
        for codec, container, timing, interp, transfer in [
            ("hevc_nvenc","mov","cfr",False,"bt709"), ("h264_nvenc","mp4","preserve",False,"arib-std-b67"),
            ("av1_nvenc","webm","preserve",False,"bt709"), ("hevc_nvenc","mkv","preserve",True,"bt709"),
            ("ffv1","mkv","preserve",False,"bt709"), ("prores","mov","preserve",False,"bt709")]:
            self.assertFalse(ok(codec,container,timing,interp,transfer))
        args = self.rolling_fixture()
        args.checkpoint_mode = "auto"
        self.assertIsNone(video_pipeline.stream_profile(args, {}, [{"first":0,"stop":8}], (3840,2160), (3840,2160), None))
        plan = [{"first":0,"stop":300},{"first":300,"stop":600}]
        src = {"trc":"bt709", "video_index":0,"w":3840,"h":2160,"matrix":"bt709","primaries":"bt709"}
        self.assertIsNotNone(video_pipeline.stream_profile(args, src, plan, (3840,2160), (3840,2160), None))
        args.checkpoint_mode = "lossless"
        self.assertIsNone(video_pipeline.stream_profile(args, src, plan, (3840,2160), (3840,2160), None))

    def test_probe_shares_one_snapshot_but_not_mutable_metadata(self):
        source, replacement = self.root / "source.mkv", self.root / "replacement.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=8:d=1",
                      "-f","lavfi","-i","sine=duration=1","-c:v","ffv1","-c:a","pcm_s16le",source])
        self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=8:d=1","-c:v","ffv1",replacement])
        with patch.object(nr_video, "_probe_bytes", wraps=nr_video._probe_bytes) as probe:
            first = nr_video.probe(self.ffprobe, str(source))
            first["audio_streams"].clear()
            second = nr_video.probe(self.ffprobe, str(source))
            self.assertEqual((second["w"], len(second["audio_streams"])), (128, 1))
            self.assertEqual(probe.call_count, 1)
            replacement.replace(source)
            third = nr_video.probe(self.ffprobe, str(source))
            self.assertEqual((third["w"], len(third["audio_streams"])), (96, 0))
            self.assertEqual(probe.call_count, 2)

    def test_resume_reuses_validated_timeline_and_repairs_a_damaged_map(self):
        source = self.root / "source.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=8:d=1","-c:v","ffv1",source])
        args = self.args(source, self.root / "out.mkv")
        self.assertEqual(self.run_video(args), 0)
        timeline = self.root / "work" / "timeline.json"
        original = timeline.read_bytes()
        with patch.object(video_pipeline, "atomic_json", wraps=atomic_json) as writes, \
             patch.object(video_pipeline, "source_timeline", wraps=source_timeline) as scan:
            self.assertEqual(self.run_video(args), 0)
            scan.assert_not_called()
            self.assertNotIn(timeline.name, [call.args[0].name for call in writes.call_args_list])
            edited = json.loads(original)
            edited["timeline"]["pts"][1] += .001
            timeline.write_text(json.dumps(edited))
            self.assertEqual(self.run_video(args), 0)
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(timeline.read_bytes(), original)
            self.assertEqual(self.calls.read_text(), "1")

    def test_audio_validation_precedes_render_and_checks_only_mapped_streams(self):
        source, result = self.root / "tracks.mkv", self.root / "result.webm"
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=8:d=1",
                      "-f","lavfi","-i","sine=duration=1","-f","lavfi","-i","sine=duration=1",
                      "-map","0:v","-map","1:a","-map","2:a","-c:v","ffv1",
                      "-c:a:0","libopus","-c:a:1","aac",source])
        self.assertEqual(nr_video.AUDIO_BY_CONTAINER["webm"], ["auto","copy","opus","none"])
        self.assertTrue(all("pcm" not in modes for modes in nr_video.AUDIO_BY_CONTAINER.values()))
        nr_video.validate_audio("webm","aac",[])
        nr_video.validate_audio("webm","copy",["opus","aac"],False)
        args = self.args(source,result,"--codec","av1_svt","--sw-preset","10")
        for mode in ("aac","flac","copy"):
            args.audio = mode
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError,"WEBM"):
                self.run_video(args)
        self.assertFalse(self.calls.exists())
        args.audio = "auto"
        self.assertEqual(self.run_video(args),0)
        audio = [s["codec_name"] for s in self.info(result)["streams"] if s["codec_type"]=="audio"]
        self.assertEqual(audio, ["opus","opus"])

    def test_anamorphic_display_aspect_survives_rotation_resize_and_preview(self):
        source, result = self.root / "source.mp4", self.root / "result.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=8:d=1",
                      "-vf","setsar=4/3","-c:v","libopenh264",source])
        for rotation, sar, dar in [(0,"4:3","64:27"),(90,"3:4","27:64")]:
            rotated = self.root / f"{rotation}.mp4"
            self.command(["-display_rotation",str(rotation),"-i",source,"-c","copy",rotated])
            src = nr_video.probe(self.ffprobe,str(rotated))
            self.assertEqual((src["sample_aspect_ratio"],src["display_aspect_ratio"]), (sar, dar))
            for scale in (1,.5):
                with self.subTest(rotation=rotation, scale=scale):
                    self.assertEqual(self.run_video(self.args(rotated,result,"--nr-scale",str(scale))),0)
                    info = self.info(result)["streams"][0]
                    self.assertEqual(info["display_aspect_ratio"], dar)
                    self.assertEqual((info["width"],info["height"]), (src["w"]*scale,src["h"]*scale))
                    self.assertEqual(video_pipeline.probe_checkpoint(self.ffprobe,result)["nb_read_frames"],"8")
            preview = render_engine.make_preview(str(result), nvenc=False)
            self.assertEqual(self.info(preview)["streams"][0]["display_aspect_ratio"],dar)

    def test_disable_preservation_keeps_only_requested_primary_audio(self):
        source, result = self.root / "source.mkv", self.root / "result.mkv"
        chapter = self.root / "chapters.txt"
        chapter.write_text(";FFMETADATA1\ntitle=Private\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=800\ntitle=DemoTitle\n")
        caption = self.root / "caption.srt"
        caption.write_text("1\n00:00:00,200 --> 00:00:00,700\nCaption\n")
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=8:d=1",
                      "-f","lavfi","-i","sine=duration=1","-f","lavfi","-i","sine=duration=1",
                      "-i",caption,"-i",chapter,"-map","0:v","-map","1:a","-map","2:a","-map","3:s",
                      "-map_metadata","4","-map_chapters","4","-c:v","ffv1","-c:a","pcm_s16le","-c:s","srt",
                      "-attach",caption,"-metadata:s:t:0","mimetype=text/plain",source])
        original = nr_video.probe(self.ffprobe,str(source))
        self.assertEqual([len(original[k]) for k in ("audio_streams","chapters","subtitle_streams","attachments")],
                         [2,1,1,1])
        for mode, tracks in [("auto",1),("none",0)]:
            self.assertEqual(self.run_video(self.args(source,result,"--preserve-media","0","--audio",mode)),0)
            after = nr_video.probe(self.ffprobe,str(result))
            self.assertEqual([len(after[k]) for k in ("audio_streams","chapters","subtitle_streams","attachments")],
                             [tracks,0,0,0])
            self.assertNotIn("Private",json.dumps(self.info(result)))

    def test_source_pts_windows_precede_export_and_reuse_validated_sidecar(self):
        folder = self.root / "uploads" / ("b"*32)
        folder.mkdir(parents=True)
        source = folder / "source.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=40:d=0.2",
                      "-vf","select='eq(n,0)+eq(n,4)+eq(n,5)+eq(n,7)'","-fps_mode","passthrough","-c:v","ffv1",source])
        item = {"path":str(source)}
        self.assertTrue(nr_video.probe(self.ffprobe,str(source))["vfr"])
        with patch.object(video_pipeline,"__file__",str(self.root/"video_pipeline.py")), \
                patch.object(video_pipeline,"source_timeline",wraps=source_timeline) as scan:
            first = video_pipeline.source_timeline_window(item, .1)
            self.assertEqual([f["source_time"] for f in first["frames"]],[0,.1,.125,.175])
            self.assertTrue(first["exact"])
            self.assertEqual((first["index"],first["total_frames"],first["duration"]),(1,4,.2))
            self.assertEqual(video_pipeline.source_timeline_window(item,.126,1)["frames"],
                             [{"index":2,"source_time":.125}])
            scan.assert_called_once()
            studio_cache.source_fingerprint(item)
            self.assertEqual(video_pipeline.source_timeline_window(item,.1),first)
            scan.assert_called_once()
            sidecar = folder/"source.timeline.json"
            sidecar.write_text("[]")
            video_pipeline._source_points.cache_clear()
            self.assertEqual(video_pipeline.source_timeline_window(item,.1,write_cache=False),first)
            self.assertEqual(sidecar.read_text(),"[]")
            self.assertEqual(video_pipeline.source_timeline_window(item,.1),first)
            self.assertEqual(scan.call_count,3)
            with self.assertRaises(ValueError):
                video_pipeline.source_timeline_window(item,float("nan"))

    def test_parallel_timestamp_scan_matches_full_decode_in_presentation_order(self):
        for encoder, options in (("libopenh264", []), ("libkvazaar", ["-kvazaar-params","preset=ultrafast:threads=2"])):
            with self.subTest(encoder=encoder):
                source = self.root / f"{encoder}.mp4"
                self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=24:d=2",
                              "-vf","select='not(eq(mod(n,5),1))'","-fps_mode","passthrough",
                              "-c:v",encoder,*options,source])
                info = nr_video.probe(self.ffprobe, str(source))
                actual = source_timeline(self.ffprobe, source, info)
                raw = subprocess.check_output(
                    [self.ffprobe, "-v","error","-select_streams","v:0","-show_frames",
                     "-show_entries","frame=best_effort_timestamp_time","-of","json",str(source)],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                expected = [round(float(f["best_effort_timestamp_time"]) - info["format_start_time"], 6)
                            for f in json.loads(raw)["frames"]]
                self.assertEqual(actual["pts"], expected)
                self.assertEqual(len(expected), 38)

    def test_cli_resume_binds_runtime_driver_adapter_and_handles_missing_identity(self):
        source, result = self.root/"source.mkv", self.root/"result.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=8:d=1","-c:v","ffv1",source])
        args = self.args(source,result)
        args.render_key = args.nr_cache_key = ""
        driver, model = self.root/"driver.dll", self.root/"nvngx_dlssnr.dll"
        for path in (driver, model, self.root/"nvngx.dll_dlssnr.dll"):
            path.write_bytes(b"unloaded fixture")
        adapter = {"luid":"fixture0","index":0,"software":False}
        runtime = video_pipeline.RuntimeIdentity
        def fake_runtime(root):
            return runtime(root,driver_paths=[driver], model_paths=[])
        with patch.object(video_pipeline,"RuntimeIdentity",side_effect=fake_runtime), \
                patch("gpu_runtime.enumerate_adapters",return_value=[adapter]):
            self.assertEqual(self.run_video(args),0)
            args.bitrate = 999
            self.assertEqual(self.run_video(args),0)
            self.assertEqual(self.calls.read_text(),"1")
            for change, calls in [(lambda:model.write_bytes(b"new model"),2),
                                  (lambda:driver.write_bytes(b"new driver"),3),
                                  (lambda:adapter.update(luid="fixture1"),4),
                                  (model.unlink,5), (lambda:None,6)]:
                change()
                self.assertEqual(self.run_video(args),0)
                self.assertEqual(len(self.calls.read_text()),calls)

    def test_clone_defers_single_payload_read_to_consumer_and_repairs_damage(self):
        source, result = self.root/"source.mkv", self.root/"result.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=8:d=2.5","-c:v","ffv1",source])
        args = self.args(source,result)
        self.assertEqual(self.run_video(args),0)
        work = Path(args.work_dir)
        segments = json.loads((work/"checkpoint.json").read_text())["segments"]
        names = {s[k] for s in segments for k in ("path","raw_path") if k in s}
        cloned = self.root/"cloned"
        with patch.object(studio_cache,"digest_file",side_effect=AssertionError("clone reread payload")):
            self.assertTrue(clone_work(work,cloned,args.render_key))
        args.work_dir = str(cloned)
        with patch.object(video_pipeline,"digest",wraps=digest) as read, redirect_stdout(io.StringIO()) as log:
            self.assertEqual(run_pipeline(args),0)
        self.assertIn('"phase":"checkpoint_hash"',log.getvalue())
        checked = [Path(call.args[0]).name for call in read.call_args_list if Path(call.args[0]).name in names]
        self.assertCountEqual(checked,names)
        self.assertEqual(self.calls.read_text(),"111")
        damaged = cloned / segments[-1]["path"]
        damaged.unlink()
        damaged.write_bytes(b"corrupted after cloning")
        self.assertEqual(self.run_video(args),0)
        self.assertEqual(self.calls.read_text(),"1111")
        self.assertEqual(digest(damaged),segments[-1]["sha256"])

    def test_clone_copy_fallback_cancels_before_committing_partial(self):
        work, cloned = self.root/"work", self.root/"clone"
        work.mkdir()
        original = work/"segment.nut"
        original.write_bytes(b"x"*(5*1024**2))
        atomic_json(work/"checkpoint.json",{"render_key":"source","segments":[
            {"path":original.name,"completed":True,"sha256":digest(original)}]})
        def cancel():
            if any(p.stat().st_size for p in cloned.glob("*.tmp")):
                raise RenderCancelled()
        with patch.object(studio_cache.os,"link",side_effect=OSError("no links")), self.assertRaises(RenderCancelled):
            clone_work(work,cloned,"source",check=cancel)
        self.assertFalse(list(cloned.iterdir()))
        self.assertEqual(original.stat().st_size,5*1024**2)

    def test_disk_preflight_stops_before_enhancing_and_can_resume(self):
        source, result = self.root / "source.mkv", self.root / "result.mkv"
        self.command(["-f", "lavfi", "-i", "testsrc2=s=128x72:r=8:d=1", "-c:v", "ffv1", source])
        args = self.args(source, result)
        with patch.object(video_pipeline.shutil, "disk_usage", return_value=SimpleNamespace(free=0,total=1024**3)), \
                patch.object(video_pipeline, "render_segment") as render, redirect_stdout(io.StringIO()) as log:
            self.assertEqual(run_pipeline(args), PAUSED)
            render.assert_not_called()
            self.assertIn('"reason":"disk_space"', log.getvalue())
        self.assertFalse(result.exists())
        self.assertEqual(self.run_video(args), 0)
        self.assertTrue(result.is_file())

    def test_final_encoding_pauses_and_recovers_without_repeating_enhancement(self):
        source = self.root / "source.mkv"
        destination = self.root / "成片"
        destination.mkdir()
        output, marker = destination / "result.mp4", self.root / "pause"
        self.command(["-f", "lavfi", "-i", "testsrc2=s=128x72:r=8:d=1",
                      "-f", "lavfi", "-i", "sine=duration=1", "-c:v", "ffv1", "-c:a", "aac", source])
        output.write_bytes(b"prior export")
        args = self.args(source, output, "--pause-file", str(marker), "--codec", "h264_nvenc")
        encode, emit, disk_usage = video_pipeline.encode_with_progress, video_pipeline.emit, video_pipeline.shutil.disk_usage
        child = ("from pathlib import Path; import sys,time; "
                 "Path(sys.argv[1]).write_bytes(b'partial video'); ")
        pause_script = child + r"print('frame=1\nout_time_us=125000\nprogress=continue',flush=True); time.sleep(30)"
        full_script = child + "sys.exit('[enc:h264_nvenc @ fixture] Error writing trailer: No space left on device')"

        def capture(kind, value):
            if value.get("encoded_frame"):
                marker.touch()
            emit(kind, value)

        popen = subprocess.Popen
        def simulate(script):
            def start(command, *rest):
                def fixture(argv, **kwargs):
                    return popen([sys.executable, "-c", script, argv[-1]], **kwargs)
                with patch.object(video_pipeline.subprocess, "Popen", side_effect=fixture):
                    return encode(command, *rest)
            return start

        def full_destination(path):
            return SimpleNamespace(free=0) if path == destination else disk_usage(path)

        with patch.object(video_pipeline, "encode_with_progress", side_effect=simulate(pause_script)), \
                patch.object(video_pipeline, "emit", side_effect=capture), redirect_stdout(io.StringIO()) as log:
            self.assertEqual(run_pipeline(args), PAUSED)
            self.assertIn("最终编码已暂停", log.getvalue())
        committed_calls = self.calls.read_text()
        self.assertTrue(committed_calls)
        self.assertFalse(list(destination.glob(".dlss-export-*")))
        self.assertEqual(output.read_bytes(), b"prior export")
        marker.unlink()

        with patch.object(video_pipeline, "encode_with_progress", side_effect=simulate(full_script)) as run, \
                redirect_stdout(io.StringIO()) as log:
            self.assertEqual(run_pipeline(args), PAUSED)
            self.assertIn('"reason":"disk_space"', log.getvalue())
            self.assertIn("成片", log.getvalue())
            run.assert_called_once()
        self.assertEqual(output.read_bytes(), b"prior export")
        self.assertFalse(list(destination.glob(".dlss-export-*")))

        with patch.object(video_pipeline.shutil, "disk_usage", side_effect=full_destination), \
                patch.object(video_pipeline, "encode_with_progress") as run, redirect_stdout(io.StringIO()) as log:
            self.assertEqual(run_pipeline(args), PAUSED)
            self.assertIn('"reason":"disk_space"', log.getvalue())
            run.assert_not_called()

        args.codec = "h264_cpu"
        self.assertEqual(self.run_video(args), 0)
        checkpoint = json.loads((self.root / "work/checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(checkpoint["metrics"]["nr_evaluated_frames"], 0)
        self.assertEqual(self.calls.read_text(), committed_calls)
        streams = self.info(output)["streams"]
        self.assertEqual([(item["codec_type"], item["codec_name"]) for item in streams],
                         [("video", "h264"), ("audio", "aac")])

    def test_sdr_vfg_downscale_preserves_native_seam_and_reuses_fragments(self):
        source, output = self.root / "source.mkv", self.root / "result.mkv"
        self.command(["-f", "lavfi", "-i", "testsrc2=s=128x72:r=8:d=2.5",
                      "-c:v", "ffv1", source])
        args = self.args(source, output, "--nr-width", "64", "--nr-height", "36", "--frame-interpolation")
        args.nvidia_profile = "rtx50"
        duplicator = self.root / "interpolate.py"
        duplicator.write_text(
            "import sys\nsize=64*36*4\n"
            "while frame := sys.stdin.buffer.read(size):\n"
            " assert len(frame)==size\n sys.stdout.buffer.write(frame*2)\n", encoding="utf-8")
        with patch.object(video_pipeline.nvidia_video, "capabilities", return_value={"upscale": False, "interpolation": "vfg"}), \
                patch.object(video_pipeline.nvidia_video, "effect_files", return_value=[duplicator]), \
                patch.object(video_pipeline, "vfx_command", return_value=[sys.executable, str(duplicator)]):
            self.assertEqual(self.run_video(args), 0)
            work = Path(args.work_dir)
            snapshot = json.loads((work / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertEqual(snapshot["dimensions"], [64, 36])
            self.assertEqual(snapshot["interpolation_rate"], "16")
            for segment in snapshot["segments"]:
                visible = video_pipeline.probe_checkpoint(self.ffprobe, work / segment["path"])
                self.assertEqual((visible["width"], visible["height"], int(visible["nb_read_frames"])), (64, 36, segment["frames"]))
                if segment.get("raw_path"):
                    tail = video_pipeline.probe_checkpoint(self.ffprobe, work / segment["raw_path"])
                    self.assertEqual((tail["width"], tail["height"]), (128, 72))
            self.assertEqual(video_pipeline.probe_checkpoint(self.ffprobe, output)["nb_read_frames"], "40")
            calls = self.calls.read_text()
            args.out = str(self.root / "again.mkv")
            self.assertEqual(self.run_video(args), 0)
            self.assertEqual(self.calls.read_text(), calls)
            self.assertEqual(json.loads((work / "checkpoint.json").read_text())["metrics"]["reused_frames"], 20)

            # A native-size checkpoint must not take compact frames after disabling VFG.
            args.frame_interpolation = False
            self.assertEqual(self.run_video(args), 0)
            native = json.loads((work / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertNotEqual(native["render_key"], snapshot["render_key"])
            self.assertEqual(native["dimensions"], [128, 72])
            self.assertEqual(native["metrics"]["reused_frames"], 0)
            self.assertEqual(video_pipeline.probe_checkpoint(self.ffprobe, args.out)["nb_read_frames"], "20")

    def test_checkpoint_probe_rejects_a_damaged_ffv1_slice(self):
        path = self.root / "checkpoint.nut"
        self.command(["-f", "lavfi", "-i", "testsrc2=s=128x72:r=8:d=1",
                      "-c:v", "ffv1", "-level", "3", "-slicecrc", "1", "-g", "1", path])
        self.assertEqual(video_pipeline.probe_checkpoint(self.ffprobe, path)["nb_read_frames"], "8")
        packets = json.loads(subprocess.check_output([self.ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "packet=pos,size", "-of", "json", str(path)], creationflags=video_pipeline.CREATE_FLAGS))
        packet = packets["packets"][3]
        damaged = int(packet["pos"]) + int(packet["size"]) // 2
        with path.open("r+b") as stream:
            stream.seek(damaged)
            value = stream.read(1)[0]
            stream.seek(damaged)
            stream.write(bytes([value ^ 1]))
        with self.assertRaises(RuntimeError):
            video_pipeline.probe_checkpoint(self.ffprobe, path)

    def test_vfr_pts_and_clip_preroll_survive_segment_boundaries(self):
        source, output = self.root/"vfr.mkv", self.root/"result.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=20:d=3","-vf","select='not(eq(mod(n,3),1))'",
                      "-fps_mode","passthrough","-c:v","ffv1",source])
        before = source_timeline(self.ffprobe,source,nr_video.probe(self.ffprobe,str(source)))
        args = self.args(source,output,"--start","0.2","--duration","2.5")
        self.assertEqual(self.run_video(args),0)
        after = source_timeline(self.ffprobe,output,nr_video.probe(self.ffprobe,str(output)))
        expected = [round(t-.25,6) for t in before["pts"] if .2-.000001 <= t < 2.7-.000001]
        self.assertEqual(len(expected),len(after["pts"]))
        self.assertTrue(np.allclose(expected,after["pts"],atol=.001), (expected,after["pts"]))
        frame_map=json.loads((self.root/"work/frame-map.json").read_text())
        self.assertEqual(frame_map["actual_start"],.25)
        checkpoint=json.loads((self.root/"work/checkpoint.json").read_text())
        self.assertGreater(len(checkpoint["segments"]),1)
        self.assertEqual(sum(x["frames"] for x in checkpoint["segments"]),len(expected))
        before_raw=subprocess.check_output([self.ffmpeg,"-v","error","-ss","0.25","-i",str(source),
            "-frames:v",str(len(expected)),"-vf",f"setparams=colorspace=smpte170m:color_primaries=smpte170m:color_trc=smpte170m,scale=flags={nr_video.SWS},format=rgba",
            "-fps_mode","passthrough","-f","rawvideo","-"],creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        after_raw=subprocess.check_output([self.ffmpeg,"-v","error","-i",str(output),"-pix_fmt","rgba","-fps_mode","passthrough","-f","rawvideo","-"],
             creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        self.assertEqual(before_raw,after_raw,"pre-roll must not duplicate, skip, or change a visible frame")

    def test_pause_resume_and_nvenc_fallback_reuse_completed_nr(self):
        source,output=self.root/"source.mkv",self.root/"result.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=8:d=2.5","-c:v","ffv1",source])
        args=self.args(source,output)
        pause=self.root/"pause"
        pause.touch();args.pause_file=str(pause)
        self.assertEqual(self.run_video(args),PAUSED)
        self.assertFalse(output.exists());self.assertFalse(self.calls.exists())
        pause.unlink()
        self.assertEqual(self.run_video(args),0)
        calls=self.calls.read_text()
        self.assertEqual(len(calls),3)
        initial_metrics=json.loads((self.root/"work/checkpoint.json").read_text())["metrics"]
        self.assertGreater(initial_metrics["nr_evaluated_frames"],0)
        args.out=str(self.root/"result.mp4");args.codec="h264_nvenc";args.bitrate=1500
        encode = video_pipeline.encode_with_progress
        def fail_nvenc(command, *rest):
            if "h264_nvenc" in command:
                raise video_pipeline.EncodeFailed("[enc:h264_nvenc @ fixture] Cannot open encoder")
            return encode(command, *rest)
        with patch.object(video_pipeline, "encode_with_progress", side_effect=fail_nvenc), patch("sys.stderr"):
            self.assertEqual(self.run_video(args),0)
        self.assertEqual(self.calls.read_text(),calls)
        checkpoint=json.loads((self.root/"work/checkpoint.json").read_text())
        self.assertEqual(checkpoint["output"]["codec"],"h264_cpu")
        self.assertEqual(checkpoint["output"]["requested_codec"],"h264_nvenc")
        self.assertEqual(checkpoint["metrics"]["reused_frames"],20)
        self.assertEqual(checkpoint["metrics"]["nr_evaluated_frames"],0)
        self.assertEqual(checkpoint["metrics"]["engine_stage_ms"],{})
        self.assertEqual(self.info(args.out)["streams"][0]["codec_name"],"h264")

    def test_pause_at_committed_segment_and_corrupt_segment_is_recomputed(self):
        source,output=self.root/"source.mkv",self.root/"result.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=8:d=2.5","-c:v","ffv1",source])
        pause=self.root/"pause"
        content=self.engine.read_text(encoding="utf-8")
        content=content.replace("while True:",f"if len(p.read_text())==1:Path({str(pause)!r}).touch()\nwhile True:")
        self.engine.write_text(content,encoding="utf-8")
        args=self.args(source,output,"--pause-file",str(pause))
        self.assertEqual(self.run_video(args),PAUSED)
        checkpoint=json.loads((self.root/"work/checkpoint.json").read_text())
        self.assertEqual(len(checkpoint["segments"]),1)
        first = checkpoint["segments"][0]
        first_hash=first["sha256"]
        work = self.root / "work"
        self.assertEqual(first["raw_start"], 0)
        self.assertNotEqual(first["raw_path"], first["path"])
        self.assertEqual(video_pipeline.probe_checkpoint(self.ffprobe, work / first["path"])["nb_read_frames"], "8")
        self.assertEqual(video_pipeline.probe_checkpoint(self.ffprobe, work / first["raw_path"])["nb_read_frames"], "2")
        copy = self.root / "cloned"
        self.assertTrue(clone_work(work, copy, checkpoint["application_render_key"]))
        self.assertEqual(digest(copy / first["raw_path"]), first["raw_sha256"])
        self.assertFalse(output.exists())
        pause.unlink()
        args.post_only = True
        with patch.object(video_pipeline, "render_segment") as render:
            self.assertEqual(self.run_video(args), PAUSED)
            render.assert_not_called()
        args.post_only = False
        with patch.object(video_pipeline, "digest", wraps=video_pipeline.digest) as read:
            self.assertEqual(self.run_video(args),0)
        self.assertEqual(sum(Path(call.args[0]).name == first["raw_path"] for call in read.call_args_list), 1)
        checkpoint=json.loads((self.root/"work/checkpoint.json").read_text())
        self.assertEqual(checkpoint["segments"][0]["sha256"],first_hash)
        self.assertEqual(self.calls.read_text(),"111")
        self.assertEqual(checkpoint["segments"][1]["seam_source_sha256"], first["raw_sha256"])
        self.assertFalse((work / "segment-000001.nut").exists())
        self.assertEqual(list(work.glob("*.partial.nut")), [])
        (self.root/"work"/checkpoint["segments"][1]["path"]).write_bytes(b"corrupt")
        self.assertEqual(self.run_video(args),0)
        self.assertEqual(self.calls.read_text(),"1111")
        (work / first["raw_path"]).write_bytes(b"corrupt prediction")
        self.assertEqual(self.run_video(args), 0)
        self.assertEqual(digest(work / first["raw_path"]), first["raw_sha256"])
        self.assertEqual(self.calls.read_text(), "11111")

    def test_cfr_is_explicit_and_media_preservation_can_be_disabled(self):
        source,output=self.root/"vfr.mkv",self.root/"result.mp4"
        self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=20:d=2","-vf","select='not(eq(mod(n,3),1))'",
                      "-fps_mode","passthrough","-c:v","ffv1",source])
        args=self.args(source,output,"--codec","h264_cpu","--timing","cfr","--preserve-media","0")
        self.assertEqual(self.run_video(args),0)
        after=source_timeline(self.ffprobe,output,nr_video.probe(self.ffprobe,str(output)))
        deltas=np.diff(after["pts"])
        self.assertLess(float(np.max(deltas)-np.min(deltas)),.0011)
        self.assertEqual(json.loads((self.root/"work/frame-map.json").read_text())["timing"],"cfr")

    def test_hdr_rgb16_intermediate_and_master_keep_precision(self):
        source,output=self.root/"hdr.mkv",self.root/"result.mkv"
        self.command(["-f","lavfi","-i","nullsrc=s=512x16:r=4:d=1,format=gbrp16le,geq=r='X/W*65535':g='X/W*65535':b='X/W*65535'",
                      "-vf","setparams=colorspace=gbr:color_primaries=bt2020:color_trc=smpte2084:range=pc",
                      "-color_primaries","bt2020","-color_trc","smpte2084","-colorspace","rgb",
                      "-c:v","ffv1","-pix_fmt","gbrp16le",source])
        source.write_bytes(hdr_metadata_fixture(source.read_bytes()))
        args=self.args(source,output)
        self.assertEqual(self.run_video(args),0)
        checkpoint=json.loads((self.root/"work/checkpoint.json").read_text())
        self.assertEqual((checkpoint["pixel_format"],checkpoint["transfer"]),("rgba64le","pq"))
        info=self.info(output)["streams"][0]
        self.assertEqual(info["color_transfer"],"smpte2084")
        self.assertEqual(nr_video.probe(self.ffprobe,str(source))["side_data"],nr_video.probe(self.ffprobe,str(output))["side_data"])
        data=subprocess.check_output([self.ffmpeg,"-v","error","-i",str(output),"-frames:v","1","-f","rawvideo","-pix_fmt","rgba64le","-"],
             creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        red=np.frombuffer(data,dtype="<u2").reshape(-1,4)[:,0]
        self.assertGreater(len(np.unique(red)),256)
        self.assertGreater(np.count_nonzero(red%257),256)
        preview=render_engine.make_preview(str(output),nvenc=False)
        self.assertTrue(preview)
        preview_info=self.info(preview)["streams"][0]
        self.assertEqual((preview_info["color_transfer"],preview_info["color_primaries"]),("bt709","bt709"))

    def test_audio_can_begin_before_first_video_pts(self):
        source,output=self.root/"offset.mkv",self.root/"result.mkv"
        self.command(["-itsoffset","0.125","-f","lavfi","-i","testsrc2=s=96x64:r=8:d=1",
                      "-f","lavfi","-i","sine=duration=1.125","-map","0:v","-map","1:a","-c:v","ffv1","-c:a","pcm_s16le",source])
        info=nr_video.probe(self.ffprobe,str(source))
        self.assertEqual(info["duration"],1.125)
        self.assertEqual(self.run_video(self.args(source,output)),0)
        checkpoint=json.loads((self.root/"work/checkpoint.json").read_text())
        self.assertEqual(checkpoint["actual_start"],.125)
        self.assertEqual(checkpoint["total_frames"],8)
        self.assertEqual(checkpoint["duration"],1)

    def test_p3_hdr_keeps_original_encoded_anchor_and_h264_is_sdr(self):
        source,output=self.root/"p3.mkv",self.root/"result.mkv"
        self.command(["-f","lavfi","-i","nullsrc=s=256x64:r=4:d=1,format=gbrp16le,geq=r='X/W*65535':g='X/W*32767':b='X/W*16383'",
                      "-vf","setparams=colorspace=gbr:color_primaries=smpte432:color_trc=smpte2084:range=pc",
                      "-c:v","ffv1","-pix_fmt","gbrp16le",source])
        args=self.args(source,output)
        self.assertEqual(self.run_video(args),0)
        checkpoint=json.loads((self.root/"work/checkpoint.json").read_text())
        self.assertEqual(checkpoint["working_primaries"],"smpte432")
        def raw(path):
            return subprocess.check_output([self.ffmpeg,"-v","error","-i",str(path),"-f","rawvideo","-pix_fmt","rgba64le","-"],
                    creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        self.assertEqual(raw(source),raw(output))
        args.out=str(self.root/"sdr.mp4");args.codec="h264_cpu"
        self.assertEqual(self.run_video(args),0)
        self.assertEqual(nr_video.probe(self.ffprobe,args.out)["trc"],"bt709")
        self.assertEqual(json.loads((self.root/"work/checkpoint.json").read_text())["output"]["hdr_mode"],"sdr_tonemapped")

    def test_aac_copy_preserves_short_tracks_and_clip_end(self):
        source,output=self.root/"aac.mp4",self.root/"result.mp4"
        self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=8:d=2",
                      "-f","lavfi","-i","sine=sample_rate=48000:duration=2",
                      "-itsoffset","0.125","-f","lavfi","-i","sine=sample_rate=48000:duration=0.937",
                      "-map","0:v","-map","1:a","-map","2:a","-c:v","libopenh264","-c:a","aac",source])
        self.assertEqual(self.run_video(self.args(source,output,"--codec","h264_cpu","--duration","1.25")),0)
        original=[s for s in self.info(source)["streams"] if s["codec_type"]=="audio"]
        audio=[s for s in self.info(output)["streams"] if s["codec_type"]=="audio"]
        self.assertEqual(len(audio),2)
        for before,after in zip(original,audio):
            start,duration=float(before["start_time"]),float(before["duration"])
            self.assertEqual(after["codec_name"],"aac")
            self.assertAlmostEqual(float(after["start_time"]),start,delta=.0001)
            self.assertAlmostEqual(float(after["start_time"])+float(after["duration"]),min(1.25,start+duration),delta=.0001)

    def test_multiple_audio_subtitles_and_languages_preserved_compatibly(self):
        source,output=self.root/"media.mkv",self.root/"result.mp4"
        subtitle=self.root/"captions.srt"
        subtitle.write_text("1\n00:00:00,200 --> 00:00:01,700\nCaption\n",encoding="utf-8")
        self.command(["-f","lavfi","-i","testsrc2=s=128x72:r=8:d=2","-f","lavfi","-i","sine=frequency=440:duration=2",
                      "-f","lavfi","-i","sine=frequency=880:duration=2","-i",subtitle,"-map","0:v","-map","1:a","-map","2:a","-map","3:s",
                      "-c:v","ffv1","-c:a","pcm_s16le","-c:s","srt","-metadata:s:a:0","language=eng","-metadata:s:a:1","language=jpn",source])
        args=self.args(source,output,"--codec","h264_cpu","--bitrate","1500")
        self.assertEqual(self.run_video(args),0)
        streams=self.info(output)["streams"]
        audio=[s for s in streams if s["codec_type"]=="audio"]
        self.assertEqual(len(audio),2)
        self.assertEqual([s["tags"]["language"] for s in audio],["eng","jpn"])
        subtitles=[s for s in streams if s["codec_type"]=="subtitle"]
        self.assertEqual([s["codec_name"] for s in subtitles],["mov_text"])

    def test_clipped_chapters_drop_empty_entries_and_shift_to_result_time(self):
        source,output=self.root/"chapters.mkv",self.root/"result.mkv"
        metadata=self.root/"chapters.ffmetadata"
        metadata.write_text(";FFMETADATA1\ntitle=Example\n"+"".join(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={i*1000}\nEND={(i+1)*1000}\ntitle=Chapter {i+1}\n" for i in range(3)),encoding="utf-8")
        self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=8:d=3","-i",metadata,"-map_metadata","1","-map_chapters","1","-c:v","ffv1",source])
        self.assertEqual(self.run_video(self.args(source,output,"--start","1","--duration","1.5")),0)
        chapters=json.loads(subprocess.check_output([self.ffprobe,"-v","error","-show_chapters","-of","json",str(output)],
             creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)))["chapters"]
        self.assertEqual([c["tags"]["title"] for c in chapters],["Chapter 2","Chapter 3"])
        self.assertEqual([(float(c["start_time"]),float(c["end_time"])) for c in chapters],[(0,1),(1,1.5)])

    def test_quality_diagnostics_report_exact_identity_and_translation(self):
        source=self.root/"source.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=8:d=1","-c:v","ffv1",source])
        report=analyze(source,source,max_frames=8,width=96)
        self.assertTrue(report["exact_pixels"])
        self.assertAlmostEqual(report["global_luma_ssim"],1)
        self.assertAlmostEqual(report["correction_temporal_error"],0)
        self.assertEqual(report["matched_frames"],8)
        self.assertTrue(all(frame["pts_error_ms"]==0 for frame in report["frames"]))
        rng=np.random.default_rng(5);original=rng.random((64,96))
        shifted=np.roll(original,(2,-3),axis=(0,1))
        self.assertEqual(global_shift(original,shifted),(2,-3))

    def test_segment_encodes_the_blend_once_in_both_precisions(self):
        # Make the two passes of the same source frames disagree maximally.
        script = self.engine.read_text(encoding="utf-8").replace(
            "sys.stdout.buffer.write(b)",
            "value=0 if Path(sys.argv[sys.argv.index('--nr-cache-dir')+1]).name=='segment-000000' else 255\n"
            " sys.stdout.buffer.write(bytes([value])*len(b))")
        self.engine.write_text(script, encoding="utf-8")
        for fmt, raw, dtype, maximum in (("yuv420p", "rgba", np.uint8, 255),
                                          ("gbrp16le", "rgba64le", "<u2", 65535)):
            with self.subTest(pixel_format=fmt):
                source = self.root / f"source-{fmt}.mkv"
                self.command(["-f","lavfi","-i","testsrc2=s=96x64:r=16:d=2.0625",
                              "-pix_fmt",fmt,"-c:v","ffv1",source])
                work = self.root / fmt
                args = self.args(source, self.root / f"out-{fmt}.mkv", "--work-dir", str(work))
                with patch.object(video_pipeline, "resolve_seam", side_effect=AssertionError("second encode")):
                    self.assertEqual(self.run_video(args), 0)
                segments = json.loads((work / "checkpoint.json").read_text())["segments"]
                self.assertEqual([s["seam_frames"] for s in segments], [0, 4, 1])
                self.assertTrue(segments[1]["metrics"]["seam_in_checkpoint_encode"])
                data = subprocess.check_output(
                    [self.ffmpeg, "-v","error","-i",str(work/segments[1]["path"]),
                     "-pix_fmt",raw,"-fps_mode","passthrough","-f","rawvideo","-"],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                pixels = np.frombuffer(data, dtype=dtype).reshape(-1, 64, 96, 4)
                np.testing.assert_allclose(pixels[:,0,0,0],
                    [0, maximum//3, 2*maximum//3] + [maximum]*13, atol=1)
                self.assertFalse(list(work.glob("*.partial.nut")))

    def test_prediction_overlap_keeps_old_first_frame_and_new_last_frame(self):
        work=self.root.resolve()
        for name,color,count in [("old","black",8),("tail","black",4),("new","white",4)]:
            self.command(["-f","lavfi","-i",f"color={color}:s=64x64:r=8","-frames:v",str(count),
                          "-pix_fmt","bgra","-c:v","ffv1","-f","nut",work/f"{name}.nut"])
        previous={"frames":4,"stored_frames":8,"raw_path":"old.nut","raw_sha256":digest(work/"old.nut"),
                  "path":"old.nut","sha256":digest(work/"old.nut")}
        current={"index":1,"first":4,"stop":8,"source_start":.5,"frames":4,"stored_frames":4,
                 "path":"new.nut"}
        bounded = {**previous, "raw_path":"tail.nut", "raw_sha256":digest(work/"tail.nut"), "raw_start":0}
        for predecessor in (previous, bounded):
            resolved=resolve_seam(current,predecessor,{"pts":[i/8 for i in range(8)]},work,self.ffmpeg,"rgba",{})
            raw=subprocess.check_output([self.ffmpeg,"-v","error","-i",str(work/resolved["path"]),"-pix_fmt","rgb24","-f","rawvideo","-"],
                    creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            pixels=np.frombuffer(raw,np.uint8).reshape(-1,64,64,3)
            self.assertEqual(pixels[:,0,0,0].tolist(),[0,85,170,255])

    def test_single_layer_uses_buffered_frame_pipes_and_forwards_eof(self):
        # Transfer more than a pipe buffer, then read to EOF on both edges.
        copy = [sys.executable, "-c", "import sys,shutil;shutil.copyfileobj(sys.stdin.buffer,sys.stdout.buffer)"]
        data = bytes(range(256)) * 20000
        with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst, \
                patch.object(video_pipeline, "frame_pipe", wraps=video_pipeline.frame_pipe) as pipes:
            src.write(data)
            src.seek(0)
            video_pipeline.monitor_pipeline([copy] * 3, 1, 0, 0, 1, SimpleNamespace(stall_timeout=10),
                                            input_stream=src, output_stream=dst)
            self.assertEqual(pipes.call_count, 2)
            dst.seek(0)
            self.assertTrue(dst.read() == data)

    @unittest.skipUnless(os.name == "nt", "buffered Windows frame pipes")
    def test_prepared_segment_consumes_once_or_closes_on_pause(self):
        args = SimpleNamespace(stall_timeout=10)
        command = ["video2dlssnr.exe", "--nr-video"]
        decode = ["ffmpeg.exe", "-i", "input.mp4"]
        generate = [sys.executable, "-c", "import sys;sys.stdout.buffer.write(bytes(range(256))*20000)"]
        copy = [sys.executable, "-c", "import sys,shutil;shutil.copyfileobj(sys.stdin.buffer,sys.stdout.buffer)"]
        spawn = subprocess.Popen
        self.addCleanup(video_pipeline.discard_prepared_segment, args)
        with patch.object(subprocess, "Popen", side_effect=lambda cmd, **kw: spawn(generate if cmd==decode else copy, **kw)) as start:
            video_pipeline.prepare_next_segment(args, decode, copy)
            start.assert_not_called()
            video_pipeline.prepare_next_segment(args, decode, command)
            pending = args._prepared_segment[1]
            video_pipeline.discard_prepared_segment(args)
            self.assertTrue(all(p.poll() is not None and p.stderr.closed for p in pending))
            video_pipeline.prepare_next_segment(args, decode, command)
        with tempfile.TemporaryFile() as dst:
            metrics = video_pipeline.monitor_pipeline([decode, command, copy], 1, 0, 0, 1, args, output_stream=dst)
            self.assertTrue(metrics["prepared_input"])
            dst.seek(0)
            self.assertTrue(dst.read() == bytes(range(256)) * 20000)
        self.assertFalse(hasattr(args, "_prepared_segment"))

    def test_motion_failure_pauses_instead_of_accepting_zero_vectors(self):
        for code in (0, 1):
            engine = [sys.executable, "-c", "import sys;print('NVOFA execute failed (status 5)',file=sys.stderr);"
                      f"sys.exit({code})"]
            with self.assertRaisesRegex(video_pipeline.LayerPaused, "光流计算中断"):
                video_pipeline.monitor_pipeline([engine], 12, 0, 0, 12, SimpleNamespace(stall_timeout=10),
                                                names=["engine"])

    def test_progress_keeps_previous_work_across_warmup_excluding_reused_frames(self):
        engine = [sys.executable, "-c", "import sys;print('NRPROG 1 2.0',file=sys.stderr)"]
        args = SimpleNamespace(stall_timeout=10, _progress_origin=(700, time.monotonic() - 30))
        with patch.object(video_pipeline, "emit") as emit:
            video_pipeline.monitor_pipeline([engine], 300, 1000, 16, 1600, args, names=["engine"])
        data = emit.call_args.args[1]
        self.assertEqual(data["frame"], 1000)
        self.assertGreater(data["fps"], 8)
        self.assertLessEqual(data["fps"], 10)
        self.assertNotEqual(data["eta"], "--:--")

    def test_prefetch_during_teardown_requires_complete_report_and_no_pause(self):
        engine = [sys.executable, "-c", "import sys,time;print('NRMETRIC {\"frames\":8,\"stack_mode\":\"resident\"}',"
                  "file=sys.stderr,flush=True);time.sleep(.35)"]
        decoder, tool = ["ffmpeg.exe"], ["video2dlssnr.exe"]
        single = [*engine[:2], engine[2].replace('"stack_mode":"resident"', '"nr_evaluated_frames":8')]
        for command, expected, pause, ready in [(engine, 8, None, True), (single, 8, None, True),
                                                 (engine, 7, None, False), (single, 8, self.root, False)]:
            args = SimpleNamespace(stall_timeout=10, pause_file=pause)
            with patch.object(video_pipeline, "prepare_next_segment",
                              side_effect=lambda a, *_: setattr(a, "_prepared_segment", True)) as prepare:
                result = video_pipeline.monitor_pipeline([command], 8, 0, 0, 16, args, names=["engine"],
                                                         next_input=(expected, decoder, tool))
            self.assertEqual(prepare.call_count, int(ready))
            self.assertEqual(result["prepared_during_teardown"], ready)

    @unittest.skipUnless(os.name == "nt", "buffered Windows frame pipes")
    def test_prepared_segment_rejects_changed_seek(self):
        args = SimpleNamespace(stall_timeout=10)
        engine = ["video2dlssnr.exe"]
        seek = ["ffmpeg.exe", "-ss", "0"]
        copy = [sys.executable, "-c", "import sys,shutil;shutil.copyfileobj(sys.stdin.buffer,sys.stdout.buffer)"]
        spawn = subprocess.Popen

        def launch(cmd, **kwargs):
            if cmd[0] == "ffmpeg.exe":
                return spawn([sys.executable, "-c", "import sys;sys.stdout.write(sys.argv[1])", cmd[-1]], **kwargs)
            return spawn(copy, **kwargs)

        self.addCleanup(video_pipeline.discard_prepared_segment, args)
        with patch.object(subprocess, "Popen", side_effect=launch), tempfile.TemporaryFile() as dst:
            video_pipeline.prepare_next_segment(args, seek, engine)
            stale = args._prepared_segment[1]
            commands = [["ffmpeg.exe", "-ss", "1"], engine, copy]
            metrics = video_pipeline.monitor_pipeline(commands, 1, 0, 0, 1, args, output_stream=dst)
            self.assertFalse(metrics["prepared_input"])
            self.assertTrue(all(p.poll() is not None and p.stderr.closed for p in stale))
            dst.seek(0)
            self.assertEqual(dst.read(), b"1")

    @unittest.skipUnless(os.name == "nt", "buffered Windows frame pipes")
    def test_prepared_segment_partial_launch_reaps_decoder(self):
        args = SimpleNamespace()
        decoder = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(20)"],
                                   stderr=subprocess.PIPE, creationflags=video_pipeline.CREATE_FLAGS)
        self.addCleanup(decoder.kill)
        with patch.object(subprocess, "Popen", side_effect=[decoder, OSError("busy")]):
            video_pipeline.prepare_next_segment(args, ["ffmpeg.exe"], ["video2dlssnr.exe"])
        self.assertFalse(hasattr(args, "_prepared_segment"))
        self.assertIsNotNone(decoder.poll())
        self.assertTrue(decoder.stderr.closed)

    def test_hdr_proxy_resize_is_display_only_and_preserves_aspect(self):
        src = dict(w=3840, h=2160, trc="smpte2084", primaries="bt2020", matrix="bt2020nc", range="tv")
        proxy = video_pipeline.sdr_proxy_filter(src, bounds=(1280, 720))
        self.assertLess(proxy.index(":w=1280:h=720"), proxy.index("tonemap="))
        portrait = dict(src, w=2160, h=3840, trc="arib-std-b67")
        self.assertIn(":w=404:h=720", video_pipeline.sdr_proxy_filter(portrait, bounds=(1280, 720)))
        self.assertNotIn(":w=", video_pipeline.sdr_proxy_filter(src))
        small = dict(src, w=640, h=360)
        self.assertEqual(video_pipeline.sdr_proxy_filter(small),
                         video_pipeline.sdr_proxy_filter(small, bounds=(1280, 720)))

    def test_whole_preview_uses_planar_hevc_decode_and_falls_back_on_av1_errors(self):
        info = dict(trc="arib-std-b67", pix_fmt="yuv420p10le", w=3840, h=2160,
                    primaries="bt2020", matrix="bt2020nc", range="tv")
        with patch.object(render_engine, "find_tool", return_value=self.ffmpeg), \
                patch.object(subprocess, "run", side_effect=[SimpleNamespace(returncode=n) for n in (0, 1, 0)]) as run:
            for codec in ("hevc", "av1"):
                self.assertTrue(render_engine.make_preview("test.mp4", info=dict(info, video_codec=codec)))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(["-hwaccel" in cmd for cmd in commands], [False, True, False])
        self.assertTrue(all("h264_nvenc" in cmd for cmd in commands))
        self.assertEqual(["hwdownload" in cmd[cmd.index("-vf") + 1] for cmd in commands], [False, True, False])

    def test_nvdec_proxy_preserves_chroma_siting_before_tone_mapping(self):
        stream = dict(codec_type="video", codec_name="av1", width=3840, height=2160,
                      pix_fmt="yuv420p10le", color_transfer="smpte2084", color_space="bt2020nc",
                      color_primaries="bt2020", avg_frame_rate="24/1", chroma_location="topleft")
        with patch.object(nr_video, "_probe_bytes", return_value=json.dumps({"streams": [stream]})):
            info = nr_video.probe(self.ffprobe, "source.mkv", cache=False)
        self.assertEqual(info["chroma_location"], "topleft")
        with patch.object(render_engine, "find_tool", return_value=self.ffmpeg), \
                patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0)) as call:
            for location in ("topleft", "left", None, "top,negate"):
                render_engine.make_preview("source.mkv", info=dict(info, chroma_location=location))
                cmd = call.call_args.args[0]
                filters = cmd[cmd.index("-vf") + 1]
                self.assertIn("hwdownload", filters)
                if location in ("topleft", "left"):
                    self.assertIn(f"format=yuv420p10le,setparams=chroma_location={location},zscale=", filters)
                else:
                    self.assertNotIn("chroma_location", filters)
                    self.assertNotIn("negate", filters)

    def test_hdr_source_display_proxy_preserves_vfr_pts_and_reports_real_progress(self):
        source=self.root/"hdr-vfr.mkv"
        self.command(["-itsoffset","0.125","-f","lavfi","-i","nullsrc=s=256x64:r=20:d=2.5,format=gbrp16le,geq=r='X/W*65535':g='X/W*32767':b='X/W*16383'",
                      "-f","lavfi","-i","sine=duration=2.625","-map","0:v","-map","1:a",
                      "-vf","select='not(eq(mod(n,3),1))',setparams=colorspace=gbr:color_primaries=bt2020:color_trc=smpte2084:range=pc",
                      "-fps_mode","passthrough","-c:v","ffv1","-pix_fmt","gbrp16le","-c:a","pcm_s16le",source])
        before=source_timeline(self.ffprobe,source,nr_video.probe(self.ffprobe,str(source)))
        updates=[];group=ProcessGroup()
        destination=self.root/"source_preview.partial.mp4"
        try:preview=render_engine.make_preview(str(source),runner=group,nvenc=False,progress=updates.append,destination=destination)
        finally:group.close()
        self.assertTrue(preview)
        self.assertEqual(preview,str(destination))
        info=nr_video.probe(self.ffprobe,str(preview))
        after=source_timeline(self.ffprobe,preview,info)
        self.assertEqual(len(before["pts"]),len(after["pts"]))
        self.assertTrue(np.allclose(before["pts"],after["pts"],atol=.000001),(before["pts"],after["pts"]))
        self.assertEqual((info["trc"],info["primaries"]),("bt709","bt709"))
        self.assertTrue(updates)
        self.assertTrue(all(update["phase"]=="preview" and 0<=update["progress"]<=99 for update in updates))
        self.assertGreater(updates[-1]["preview_frame"],0)

    def test_six_channel_aac_display_copy_is_stereo_and_preserves_the_master(self):
        import studio_previews
        master, target = self.root/"result.mp4", self.root/"result_preview.mp4"
        self.command(["-f","lavfi","-i","testsrc2=s=256x144:r=24:d=1",
                      "-f","lavfi","-i","anullsrc=r=48000:cl=5.1(side):d=1",
                      "-c:v","libopenh264","-b:v","500k","-c:a","aac",master])
        before = digest(master)
        self.assertEqual(self.info(master)["streams"][1]["channels"], 6)
        group = ProcessGroup()
        try:
            self.assertEqual(studio_previews.build_result(master, target, group, False, None), target)
        finally:
            group.close()
        video, audio = self.info(target)["streams"]
        self.assertEqual((video["codec_name"], video["color_transfer"], audio["channel_layout"]), ("h264","bt709","stereo"))
        self.assertEqual(digest(master), before)
        self.assertFalse(list(self.root.glob("*.partial.mp4")))
        for mode, seconds, expected in [("append", 299, False), ("append", 300, True), ("stream", 600, False)]:
            self.assertEqual(studio_previews.defer_display({"duration":seconds}, {"checkpoint_mode":mode}), expected)

    def test_playback_copy_is_muted_downsized_and_preserves_variable_frame_times(self):
        import studio_previews
        source=self.root/"result.mkv"
        self.command(["-f","lavfi","-i","testsrc2=s=1600x900:r=24:d=0.5","-f","lavfi","-i","sine=duration=0.5",
                      "-vf","select='not(eq(mod(n,3),1))'","-fps_mode","passthrough",
                      "-c:v","ffv1","-c:a","pcm_s16le",source])
        before=digest(source)
        times=source_timeline(self.ffprobe,source,nr_video.probe(self.ffprobe,str(source)))
        target=self.root/"playback.mp4"
        group=ProcessGroup()
        try:
            self.assertTrue(studio_previews.playback(source,target,group,False))
            info=nr_video.probe(self.ffprobe,str(target))
            self.assertEqual((info["w"],info["h"],info["video_codec"]),(1280,720,"h264"))
            self.assertFalse(info.get("audio_streams"))
            after=source_timeline(self.ffprobe,target,info)
            np.testing.assert_allclose(times["pts"],after["pts"],atol=.000001)
            self.assertFalse(studio_previews.playback(target,self.root/"redundant.mp4",group,False))
            self.assertEqual(before,digest(source))
            self.assertFalse(list(self.root.glob("*.partial.mp4")))
        finally:
            group.close()

    def test_timeline_cache_invalidates_source_tool_and_payload_changes(self):
        path=self.root/"source.timeline.json"
        timeline={"pts":[0,.05,.15],"end":.2,"origin":0}
        saved=timeline_payload(timeline,"source-a","probe-a")
        atomic_json(path,saved)
        self.assertEqual(read_timeline_cache(path,"source-a","probe-a"),timeline)
        self.assertIsNone(read_timeline_cache(path,"source-b","probe-a"))
        self.assertIsNone(read_timeline_cache(path,"source-a","probe-b"))
        saved["timeline"]["pts"][1]=.1
        atomic_json(path,saved)
        self.assertIsNone(read_timeline_cache(path,"source-a","probe-a"))

    @unittest.skipUnless(os.name=="nt","Windows rename sharing semantics")
    def test_atomic_json_retries_transient_windows_replace_denials(self):
        original_replace=Path.replace
        for code in (5,32):
            with self.subTest(winerror=code):
                path=self.root/f"checkpoint-{code}.json"
                original=b'{"state":"previous-complete"}'
                path.write_bytes(original)
                foreign=path.with_name(path.name+".tmp")
                foreign.write_bytes(b"another writer or retained diagnostic")
                attempts=[]
                def replace(temporary,target):
                    attempts.append(str(temporary))
                    self.assertEqual(path.read_bytes(),original)
                    if len(attempts)==1:
                        error=PermissionError(13,"temporarily denied")
                        error.winerror=code
                        raise error
                    return original_replace(temporary,target)
                with patch.object(Path,"replace",new=replace),patch.object(video_pipeline.time,"sleep") as sleeper:
                    atomic_json(path,{"state":"new-complete"})
                self.assertEqual(json.loads(path.read_text()),{"state":"new-complete"})
                self.assertEqual(len(attempts),2)
                sleeper.assert_called_once()
                self.assertEqual(foreign.read_bytes(),b"another writer or retained diagnostic")
                self.assertEqual(list(self.root.glob(path.name+".*.tmp")),[])

    @unittest.skipUnless(os.name=="nt","Windows rename sharing semantics")
    def test_atomic_json_permanent_windows_denial_preserves_previous_record(self):
        path=self.root/"checkpoint.json"
        original=b'{"state":"previous-complete"}'
        path.write_bytes(original)
        error=PermissionError(13,"permanent ACL denial")
        error.winerror=5
        attempts=[];delays=[]
        def replace(temporary,target):
            attempts.append(str(temporary))
            self.assertEqual(path.read_bytes(),original)
            raise error
        with patch.object(Path,"replace",new=replace),patch.object(video_pipeline.time,"sleep",side_effect=delays.append):
            with self.assertRaises(PermissionError) as caught:
                atomic_json(path,{"state":"must-not-be-claimed-committed"})
        self.assertIs(caught.exception,error)
        self.assertGreater(len(attempts),1)
        self.assertLessEqual(len(attempts),12)
        self.assertLessEqual(sum(delays),4)
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(list(self.root.glob("checkpoint.json.*.tmp")),[])

    def test_atomic_json_does_not_retry_other_errors_or_delete_foreign_temp(self):
        path=self.root/"checkpoint.json";path.write_bytes(b"previous")
        error=OSError(28,"not a sharing violation");error.winerror=112
        with patch.object(Path,"replace",side_effect=error) as replace,patch.object(video_pipeline.time,"sleep") as sleeper:
            with self.assertRaises(OSError) as caught:atomic_json(path,{"state":"new"})
        self.assertIs(caught.exception,error)
        replace.assert_called_once();sleeper.assert_not_called()
        self.assertEqual(path.read_bytes(),b"previous")
        self.assertEqual(list(self.root.glob("checkpoint.json.*.tmp")),[])
        class SameId:
            hex="fixed-id"
        foreign=path.with_name(path.name+".fixed-id.tmp")
        foreign.write_bytes(b"foreign-writer-data")
        with patch.object(video_pipeline.uuid,"uuid4",return_value=SameId()):
            with self.assertRaises(FileExistsError):atomic_json(path,{"state":"new"})
        self.assertEqual(foreign.read_bytes(),b"foreign-writer-data")
        self.assertEqual(path.read_bytes(),b"previous")

    @unittest.skipUnless(os.name=="nt","Real Win32 handle sharing test")
    def test_atomic_json_waits_for_real_windows_reader_handle_release(self):
        import ctypes
        from ctypes import wintypes
        path=self.root/"完成点 checkpoint.json"
        path.write_bytes(b'{"state":"previous-complete"}')
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
        kernel.CreateFileW.restype=wintypes.HANDLE
        kernel.CloseHandle.argtypes=[wintypes.HANDLE]
        kernel.CloseHandle.restype=wintypes.BOOL
        # Deliberately omit FILE_SHARE_DELETE; this reproduces a backend reader
        # that allows data reads but temporarily prevents atomic replacement.
        handle=kernel.CreateFileW(str(path),0x80000000,0x1|0x2,None,3,0x80,None)
        self.assertNotEqual(handle,ctypes.c_void_p(-1).value)
        holder=[handle];guard=threading.Lock()
        def release():
            with guard:
                if holder[0] is not None:
                    kernel.CloseHandle(holder[0]);holder[0]=None
        timer=threading.Timer(.15,release)
        real_replace=Path.replace;denials=[]
        def observed_replace(temporary,target):
            try:return real_replace(temporary,target)
            except OSError as exc:
                denials.append(getattr(exc,"winerror",None))
                self.assertEqual(json.loads(path.read_text()),{"state":"previous-complete"})
                raise
        started=time.monotonic();timer.start()
        try:
            with patch.object(Path,"replace",new=observed_replace):atomic_json(path,{"state":"new-complete"})
        finally:
            timer.cancel();release();timer.join(timeout=1)
        self.assertTrue(any(code in {5,32,33} for code in denials),denials)
        self.assertGreaterEqual(time.monotonic()-started,.1)
        self.assertLess(time.monotonic()-started,5)
        self.assertEqual(json.loads(path.read_text()),{"state":"new-complete"})
        self.assertEqual(list(self.root.glob(path.name+".*.tmp")),[])


if __name__ == "__main__":
    unittest.main()
