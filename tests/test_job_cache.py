"""Task reuse, queue, checkpoint and ownership contracts with real files."""
import io
import hashlib
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from fastapi.testclient import TestClient
from PIL import Image
import studio_cache
import studio_server as server
from gpu_runtime import Selection
from runtime_identity import RuntimeIdentity


class JobCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dlss-job-cache-")
        self.root = Path(self.temp.name)
        self.uploads, self.outputs = self.root / "uploads", self.root / "ui_out"
        self.uploads.mkdir(); self.outputs.mkdir()
        self.selection = Selection(2, "Fixture RTX", "fixture", "rtx50", self.root / "dll", "abc")
        self.identity = {"digest": "fixture-runtime", "driver": [{"name": "driver", "version": "one"}], "model": {"digest": "one"}}
        values = dict(ROOT=self.root, UPLOADS=self.uploads, OUTPUTS=self.outputs,
                      STATE_FILE=self.root / "studio-state.json", assets={}, jobs={}, runners={},
                      cancellation={}, uploading_ids=set(), shutdown_requested=threading.Event(),
                      source_preview_queued=set(), source_preview_runners={}, source_preview_cancellation={}, still_runners={})
        self.patches = [patch.object(server, key, value) for key, value in values.items()]
        self.patches += [patch.object(server.GPU, "prepare", return_value=self.selection),
                         patch.object(server.GPU, "identity", return_value=self.identity),
                         patch.object(server.GPU, "mark_verified"),
                         patch.object(server.GPU, "mark_continuous_verified")]
        for item in self.patches:
            item.start()
        self.client = TestClient(server.api)

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def clean_cache(self, payload):
        preview = self.client.post("/api/cache/preview", json=payload)
        self.assertEqual(preview.status_code, 200, preview.text)
        result = self.client.post("/api/cache/cleanup", json={**payload, "preview_token": preview.json()["preview_token"]})
        self.assertEqual(result.status_code, 200, result.text)
        return result

    def upload(self):
        data = io.BytesIO()
        Image.new("RGB", (80, 60), "navy").save(data, "PNG")
        response = self.client.post("/api/upload", files={"file": ("photo.png", data.getvalue(), "image/png")})
        self.assertEqual(response.status_code, 200, response.text)
        return server.assets[response.json()["id"]]

    def submit(self, item, **settings):
        with patch.object(server.worker, "submit"):
            response = self.client.post("/api/jobs", json={"asset_id": item["id"], **settings})
        self.assertEqual(response.status_code, 200, response.text)
        return server.jobs[response.json()["id"]]

    def render_image(self, job, *, fallback=False):
        calls = []
        def start(command, **kwargs):
            calls.append(command)
            folder = Path(command[command.index("--out") + 1])
            def wait():
                Image.new("RGB", (160, 120), "green").save(folder / "source_nr.png")
                if fallback:
                    stage = folder / "nr-cache" / "source.nrstage"
                    stage.parent.mkdir(exist_ok=True)
                    stage.write_bytes(b"degraded")
                return 0
            log = "DLSS pass refused (test); finishing the rest bilinear\n" + "progress\n"*65 if fallback else ""
            return SimpleNamespace(stdout=io.StringIO(log + "done\n"), wait=wait)
        group = SimpleNamespace(start=start, check=lambda: None, close=Mock())
        with patch.object(server, "ProcessGroup", return_value=group):
            server.run_queued(job["id"])
        self.assertEqual(job["status"], "done", job)
        return calls

    def test_reuploaded_same_pixels_share_identity_but_request_ids_do_not(self):
        a, b = self.upload(), self.upload()
        sa = server.Settings(asset_id=a["id"], request_id="one")
        sb = server.Settings(asset_id=b["id"], request_id="two")
        self.assertEqual(studio_cache.render_keys(sa, a, self.identity), studio_cache.render_keys(sb, b, self.identity))
        sb.intensity = .5
        self.assertNotEqual(studio_cache.render_keys(sa, a, self.identity), studio_cache.render_keys(sb, b, self.identity))

    @unittest.skipUnless(os.name == "nt", "Windows renderer process tree")
    def test_completed_render_does_not_interrupt_model_mapping_write(self):
        # The updater outlives a successful renderer. Keep its write open until
        # the render worker itself has returned, even on a very fast machine.
        models = self.root / "models"
        mapping = models / "config/versions/1/files/nvngx_mapping.json"
        mapping.parent.mkdir(parents=True)
        mapping.write_text("[1]", encoding="utf8")
        identity = RuntimeIdentity(self.root, [], [models])

        def runtime(*_):
            model = identity.models()
            return {"model": model, "digest": model["digest"], "cacheable": model["stable"]}

        writer = """
from pathlib import Path
import time, sys
mapping, ready, resume = map(Path, sys.argv[1:])
data = mapping.read_bytes()
mapping.write_bytes(b"")
ready.touch()
until = time.monotonic() + 8
while not resume.exists() and time.monotonic() < until:
    time.sleep(.01)
mapping.write_bytes(data)
"""
        renderer = """
from pathlib import Path
import subprocess, sys, time, shutil
image, output, writer, mapping, ready, resume = sys.argv[1:]
shutil.copyfile(image, output)
subprocess.Popen([sys.executable, "-c", writer, mapping, ready, resume],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 creationflags=subprocess.CREATE_NO_WINDOW)
until = time.monotonic() + 5
while not Path(ready).exists() and time.monotonic() < until:
    time.sleep(.01)
assert Path(ready).exists()
"""
        item = self.upload()
        resume = self.root / "resume"
        with patch.object(server.GPU, "identities", identity), patch.object(server.GPU, "identity", side_effect=runtime), \
                patch.object(server.GPU, "public", return_value={}):
            first = self.submit(item)
            target = self.outputs / first["id"] / "source_nr.png"
            command = [sys.executable, "-c", renderer, item["path"], target, writer,
                       mapping, self.root / "ready", resume]
            try:
                with patch.object(server, "build_command", return_value=command):
                    server.run_queued(first["id"])
                self.assertEqual(first["status"], "done", first.get("message"))
                self.assertEqual(mapping.read_bytes(), b"")
            finally:
                resume.touch()
            again = self.submit(item)
            self.assertEqual(self.render_image(again), [])
            self.assertEqual(again["reused_from"], first["id"])
            self.assertEqual(again["metrics"]["nr_evaluated_frames"], 0)
            self.assertEqual(mapping.read_bytes(), b"[1]")
            mapping.write_text("[2]", encoding="utf8")
            changed = self.submit(item)
            self.assertNotEqual(first["cache_key"], changed["cache_key"])
            self.assertEqual(len(self.render_image(changed)), 1)
            self.assertFalse(changed["cache_hit"])
            mapping.write_bytes(b"")
            with patch("runtime_identity.time.sleep"):
                unreadable = self.submit(item)
                self.assertEqual(len(self.render_image(unreadable)), 1)
            self.assertFalse(unreadable["cache_safe"])

    def test_neural_cache_ignores_encoding_but_not_timing_or_warmup(self):
        item = self.upload(); item.update(kind="video", duration=60)
        a = server.Settings(asset_id=item["id"], bitrate=6000, bitrate_mode="manual")
        b = a.model_copy(update={"bitrate": 9000, "container": "mkv", "audio": "none"})
        ka, na = studio_cache.render_keys(a, item, self.identity)
        kb, nb = studio_cache.render_keys(b, item, self.identity)
        self.assertNotEqual(ka, kb); self.assertEqual(na, nb)
        for setting in ({"warmup_frames": 32}, {"timing_mode": "cfr"}, {"segment_seconds": 5}):
            self.assertNotEqual(na, studio_cache.render_keys(a.model_copy(update=setting), item, self.identity)[1])

    def test_picture_composite_controls_reuse_model_stage(self):
        item = self.upload(); a = server.Settings(asset_id=item["id"])
        b = a.model_copy(update={"detail": .7, "color": .8, "protect_region": [.1, .1, .2, .2]})
        ka, na = studio_cache.render_keys(a, item, self.identity)
        kb, nb = studio_cache.render_keys(b, item, self.identity)
        self.assertNotEqual(ka, kb); self.assertEqual(na, nb)
        changed = {**self.identity, "driver": "two"}
        self.assertNotEqual(na, studio_cache.render_keys(a, item, changed)[1])

    def test_video_model_stage_separates_controls_from_temporal_composite(self):
        item = self.upload(); item.update(kind="video", duration=60)
        a = server.Settings(asset_id=item["id"])
        b = a.model_copy(update={"detail": .7, "color": .8, "stability": .5,
                                 "protect_region": [.1, .1, .2, .2], "protect_skin": .7})
        self.assertNotEqual(studio_cache.render_keys(a, item, self.identity)[1],
                            studio_cache.render_keys(b, item, self.identity)[1])
        self.assertEqual(studio_cache.model_stage_key(a, item, self.identity),
                         studio_cache.model_stage_key(b, item, self.identity))
        changed = a.model_copy(update={"intensity": .5})
        self.assertNotEqual(studio_cache.model_stage_key(a, item, self.identity),
                            studio_cache.model_stage_key(changed, item, self.identity))

    def test_sr_fallback_warns_and_never_supplies_a_cached_result_or_stage(self):
        item = self.upload()
        first = self.submit(item)
        self.render_image(first, fallback=True)
        self.assertNotIn("bilinear", first["log"])  # warning has scrolled out
        self.assertTrue(first["sr_fallback"])
        self.assertIn("双线性插值", first["message"])
        self.assertTrue(Path(first["result_path"]).is_file())
        self.assertFalse(first["cache_safe"])
        self.assertFalse(list(self.outputs.rglob("*.nrstage")))
        self.assertIsNone(server.completed_match(first["cache_key"]))
        self.assertIsNone(server.image_stage_match(first["nr_key"]))
        self.assertEqual(server.cache_stats()["reusable_results"], 0)
        second = self.submit(item, request_id="retry")
        self.assertEqual(len(self.render_image(second)), 1)
        self.assertFalse(second.get("sr_fallback"))
        self.assertIs(server.completed_match(first["cache_key"]), second)

    def test_new_exact_job_has_private_result_and_old_cleanup_is_safe(self):
        item = self.upload(); first = self.submit(item)
        self.assertEqual(len(self.render_image(first)), 1)
        second = self.submit(item, request_id="another")
        with patch.object(server, "ProcessGroup") as group:
            server.run_queued(second["id"])
            group.assert_not_called()
        self.assertTrue(second["cache_hit"])
        self.assertEqual(second["reused_from"], first["id"])
        self.assertNotEqual(first["result_path"], second["result_path"])
        expected = Path(second["result_path"]).read_bytes()
        self.clean_cache({"include_results": True, "keep_job_ids": [second["id"]]})
        self.assertFalse(Path(first["result_path"]).exists())
        self.assertEqual(Path(second["result_path"]).read_bytes(), expected)

    def test_video_stage_can_shorten_a_selection_without_shifting_its_history(self):
        item = self.upload()
        item.update(kind="video", duration=4)
        full = server.Settings(asset_id=item["id"])
        short = full.model_copy(update={"job_kind": "clip", "clip_start": 0.0, "clip_duration": 2.0})
        def stage(settings):
            return studio_cache.model_stage_key(settings, item, self.identity)
        self.assertEqual(stage(full), stage(short))
        capped = full.model_copy(update={"frames": 30})
        self.assertEqual(stage(full), stage(capped))
        self.assertNotEqual(studio_cache.render_keys(full, item, self.identity),
                            studio_cache.render_keys(short, item, self.identity))
        for change in ({"clip_start": .5}, {"local_tone": .5}, {"warmup_frames": 0}):
            self.assertNotEqual(stage(short), stage(short.model_copy(update=change)))
        job = {"id": "short", "settings": short.model_dump(), "stage_key": stage(short)}
        server.jobs[job["id"]] = job
        work = server.OUTPUTS / job["id"] / "work"
        segment = work / "nr/segment-000000"
        segment.mkdir(parents=True)
        (segment / "model.nrvc.tmp").write_bytes(b"partial")
        self.assertFalse(list(server.video_stage_candidates(stage(short), short, item)))
        (segment / "model.nrvc").write_bytes(b"final")
        self.assertEqual(list(server.video_stage_candidates(stage(short), short, item)), [job])
        self.assertFalse(list(server.video_stage_candidates(stage(full), full, item)))
        job["settings"] = capped.model_dump()
        self.assertFalse(list(server.video_stage_candidates(stage(full), full, item)))
        self.assertFalse(list(server.video_stage_candidates(stage(full), full.model_copy(update={"frames": 40}), item)))
        self.assertEqual(list(server.video_stage_candidates(stage(full), full.model_copy(update={"frames": 20}), item)), [job])
        (work / "frame-map.json").write_text("previous selection")
        target = server.OUTPUTS / "next/work"
        self.assertTrue(studio_cache.clone_neural_cache(work, target))
        self.assertEqual([p.name for p in target.rglob("*") if p.is_file()], ["model.nrvc"])

    def test_corrupt_cached_result_is_not_reused(self):
        item = self.upload(); first = self.submit(item); self.render_image(first)
        Path(first["result_path"]).write_bytes(b"changed")
        second = self.submit(item, request_id="another")
        self.assertEqual(len(self.render_image(second)), 1)
        self.assertFalse(second["cache_hit"])

    def test_defaults_have_stable_cache_keys_after_queue_roundtrip(self):
        item = self.upload()
        for kind in ("image", "video"):
            item.update(kind=kind)
            before = server.Settings(asset_id=item["id"])
            after = server.Settings(**before.model_dump())
            for key in (server.studio_cache.render_keys, server.studio_cache.model_stage_key):
                self.assertEqual(key(before, item, self.identity), key(after, item, self.identity))

    def test_media_finishes_ranges_and_releases_a_disconnected_reader(self):
        item = self.upload()
        path = Path(item["path"])
        data = bytes(range(256)) * 8192
        path.write_bytes(data)
        url = item["url"]
        self.assertEqual(self.client.get(url).content, data)
        for start, end in ((0, 63), (512, 780006), (len(data)-129, len(data)-1)):
            response = self.client.get(url, headers={"Range": f"bytes={start}-{end}"})
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.headers["content-range"], f"bytes {start}-{end}/{len(data)}")
            self.assertEqual(response.content, data[start:end+1])
        self.assertEqual(self.client.get(url, headers={"Range": f"bytes={len(data)}-"}).status_code, 416)
        conditional = self.client.get(url, headers={"Range": "bytes=50-99", "If-Range": '"old"'})
        self.assertEqual(conditional.status_code, 200)
        self.assertEqual(conditional.content, data)
        multiple = self.client.get(url, headers={"Range": "bytes=80-95,512-543"})
        self.assertEqual(multiple.status_code, 206)
        self.assertIn(data[80:96], multiple.content)
        self.assertIn(data[512:544], multiple.content)

        async def disconnect():
            sent = asyncio.Event()
            chunks = []
            async def send(message):
                if message["type"] == "http.response.body":
                    chunks.append(message["body"])
                    sent.set()
                    await asyncio.Event().wait()  # The client stopped draining its socket.
            async def receive():
                await sent.wait()
                return {"type": "http.disconnect"}
            scope = {"type": "http", "method": "GET", "headers": [(b"range", b"bytes=1024-")]}
            current = asyncio.all_tasks()
            await asyncio.wait_for(server.asset_file(item["id"])(scope, receive, send), timeout=3)
            self.assertEqual(chunks, [data[1024:1024+server.MediaResponse.chunk_size]])
            self.assertEqual(asyncio.all_tasks(), current)
        asyncio.run(disconnect())
        path.rename(path.with_suffix(".released"))

    def test_media_preserves_send_errors_and_retires_receiver(self):
        item = self.upload()
        async def fail():
            scope = {"type": "http", "method": "GET", "headers": []}
            current = asyncio.all_tasks()
            async def receive():
                await asyncio.Event().wait()
            async def send(message):
                if message["type"] == "http.response.body":
                    raise OSError("failed write")
            with self.assertRaisesRegex(OSError, "failed write"):
                await server.asset_file(item["id"])(scope, receive, send)
            self.assertEqual(asyncio.all_tasks(), current)
        asyncio.run(fail())

    def test_source_still_is_bounded_and_disposable(self):
        item = self.upload()
        url = f"/api/assets/{item['id']}/still"
        self.assertEqual(self.client.get(url).status_code, 404)
        item.update(kind="video", preview_status="preparing")
        for timecode in ("nan", "inf", "-1"):
            self.assertEqual(self.client.get(url, params={"at": timecode}).status_code, 400)
        before = set(self.uploads.rglob("*"))
        def capture(path, seconds, runner):
            self.assertEqual(path, Path(item["path"]))
            self.assertEqual(seconds, 17.25)
            self.assertEqual(server.still_runners, {item["id"]: runner})
            self.assertEqual(server.source_still(item["id"]).status_code, 204)
            return b"frame"
        with patch.object(server.studio_previews, "source_still", side_effect=capture):
            response = self.client.get(url, params={"at": 17.25})
            self.assertEqual(response.content, b"frame")
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.headers["content-type"], "image/png")
        self.assertFalse(server.still_runners)
        self.assertEqual(set(self.uploads.rglob("*")), before)
        with patch.object(server.studio_previews, "source_still", side_effect=OSError):
            self.assertEqual(self.client.get(url).status_code, 204)
        self.assertFalse(server.still_runners)
        self.assertEqual(item["preview_status"], "preparing")
        item["preview_status"] = "ready"
        self.assertEqual(self.client.get(url).status_code, 204)

    def test_source_still_only_reads_the_owned_upload(self):
        item = self.upload()
        other = self.upload()
        item.update(kind="video", preview_status="preparing", path=other["path"])
        with patch.object(server.studio_previews, "source_still") as decode:
            self.assertEqual(self.client.get(f"/api/assets/{item['id']}/still").status_code, 404)
            decode.assert_not_called()

    def test_checkpoint_validation_keeps_render_percentage(self):
        job = {"progress": 45}
        job.update(server.progress_values('NRINFO {"phase":"checkpoint_hash","bytes":0,"total_bytes":4096}'))
        self.assertEqual(job["progress"], 45)
        self.assertEqual(job["checkpoint_total_bytes"], 4096)
        self.assertEqual(job["phase"], "analyzing")

    def test_existing_preview_is_preserved_when_refreshing_media_metadata(self):
        item = self.upload()
        item.update(kind="video", preview_status="ready", preview_url="/kept")
        info = dict(fps=25, vfr=True, video_codec="hevc", sample_aspect_ratio="8:9",
                    audio_streams=[{"codec_name": "aac"}, {"codec_name": "flac"}])
        with patch.object(server.nr_video, "probe", return_value=info) as probe, \
                patch.object(server, "enqueue_source_preview") as preview:
            for _ in range(2):
                data = self.client.get(f"/api/assets/{item['id']}/info").json()
                self.assertEqual(data["audio_codecs"], ["aac", "flac"])
                self.assertEqual(data["preview_url"], "/kept")
                self.assertTrue(data["variable_frame_rate"])
            probe.assert_called_once()
            preview.assert_not_called()

    def test_display_proxy_uses_pixel_format_even_when_raw_bit_count_is_absent(self):
        for codec, suffix, pixel, needed in [
            ("h264", ".mp4", "yuv420p", False), ("h264", ".m4v", "yuvj420p", False),
            ("h264", ".mp4", "yuv420p10le", True), ("h264", ".mp4", "yuv444p", True),
            ("vp9", ".webm", "yuv422p10le", True), ("vp9", ".webm", "yuv420p10le", False),
            ("av1", ".mp4", "yuv444p", True), ("av1", ".mp4", "yuv420p10le", False),
        ]:
            with self.subTest(codec=codec, pixel=pixel):
                info = dict(w=3840, h=2160, fps=60, video_codec=codec, pix_fmt=pixel, bits=0)
                self.assertEqual(server.source_preview_needed(info, suffix), needed)
                self.assertTrue(server.source_preview_needed({**info, "trc": "smpte2084"}, suffix))

    def test_history_refreshes_an_old_direct_play_decision_only_when_opened(self):
        info = dict(w=320, h=180, duration=1, fps=24, video_codec="h264", pix_fmt="yuv420p")
        with patch.object(server.nr_video, "probe", return_value=info):
            response = self.client.post("/api/upload", files={"file": ("video.mp4", b"source", "video/mp4")})
        item = server.assets[response.json()["id"]]
        self.assertEqual(item["preview_status"], "not_needed")
        item.pop("pixel_format")
        job = self.submit(item)
        url = f"/api/jobs/{job['id']}"
        with patch.object(server.nr_video, "probe", return_value={**info, "pix_fmt": "yuv444p"}) as probe, \
                patch.object(server.preview_worker, "submit") as submit:
            self.client.get("/api/jobs")
            self.client.get(url + "?poll=1")
            probe.assert_not_called()
            for endpoint in (url, url, item["url"] + "/info"):
                data = self.client.get(endpoint).json()
                asset = data.get("asset", data)
                self.assertEqual(asset["preview_status"], "preparing")
                self.assertEqual(asset["pixel_format"], "yuv444p")
            probe.assert_called_once()
            submit.assert_called_once()
        self.assertEqual(self.client.get(item["url"]).content, b"source")

    def test_missing_display_files_do_not_break_history_or_hide_the_master(self):
        item = self.upload()
        item.update(kind="video", preview_status="ready", preview_url=item["url"] + "/preview",
                    source_preview_path=str(Path(item["path"]).with_name("source_preview.mp4")),
                    **server.video_metadata(dict(fps=24, duration=1, video_codec="hevc")))
        job = self.submit(item)
        folder = self.outputs / job["id"]
        folder.mkdir()
        master = folder / "result.mkv"
        master.write_bytes(b"lossless master")
        url = f"/api/jobs/{job['id']}"
        job.update(status="done", preview=url + "/preview", preview_path=str(folder / "missing.mp4"),
                   result_path=str(master), download=url + "/download")
        with patch.object(server.preview_worker, "submit") as submit:
            record = self.client.get(url).json()
            self.assertEqual(record["asset"]["preview_status"], "preparing")
            self.assertIsNone(record["asset"]["preview_url"])
            self.assertIsNone(record["preview"])
            submit.assert_called_once()
        self.assertEqual(self.client.get(record["download"]).content, b"lossless master")

    def display_job(self):
        item = self.upload()
        item.update(kind="video", preview_status="not_needed", **server.video_metadata(dict(fps=24, duration=1)))
        job = self.submit(item)
        folder = self.outputs / job["id"]
        folder.mkdir()
        master = folder / "result.mp4"
        master.write_bytes(b"finished video")
        job.update(status="done", phase="done", resume_supported=True, preview_deferred=True,
                   result_path=str(master), result_sha256=studio_cache.digest_file(master),
                   result_stat=[master.stat().st_size,master.stat().st_mtime_ns])
        return job, master, "/api/jobs/" + job["id"] + "/display-preview"

    def test_preview_deferral_needs_five_minutes_and_a_seekable_master(self):
        defer = server.studio_previews.defer_display
        self.assertFalse(defer({"duration": 299.99}, {"checkpoint_mode": "append"}))
        self.assertFalse(defer({"duration": 600}, {"checkpoint_mode": "stream"}))
        self.assertFalse(defer({}, {"checkpoint_mode": "append"}))
        self.assertTrue(defer({"duration": 300}, {"checkpoint_mode": "append"}))

    def test_preview_failure_preserves_existing_copy_and_discards_unverified_output(self):
        _, master, _ = self.display_job()
        display = server.studio_previews
        target = master.with_name("result_preview.mp4")
        target.write_bytes(b"previous preview")

        def encode(source, *, destination, **kwargs):
            self.assertNotEqual(Path(destination), target)
            Path(destination).write_bytes(b"short preview")
            return destination

        with patch.object(display.engine, "make_preview", side_effect=encode) as make, \
                patch.object(display.shutil, "disk_usage") as usage, \
                patch.object(display.nr_video, "probe", return_value={"video_codec": "h264", "trc": "bt709", "duration": 1}):
            for free, reason in [(1024, "可用空间"), (2 << 30, "时长")]:
                usage.return_value = SimpleNamespace(free=free)
                with self.assertRaisesRegex(display.DisplayError, reason):
                    display.build_result(master, target, Mock(), True, None, {"duration": 300, "fps": 24})
                self.assertEqual(target.read_bytes(), b"previous preview")
                self.assertEqual(master.read_bytes(), b"finished video")
                self.assertFalse(list(master.parent.glob("*.partial.mp4")))
            make.assert_called_once()

    def test_rebuild_missing_result_preview_is_owned_cancellable_and_durable(self):
        job, master, path = self.display_job()
        entering, ready = threading.Event(), threading.Event()

        def build(source, output, group, nvenc, progress):
            self.assertEqual(source, master)
            progress({"progress": 31})
            entering.set()
            ready.wait(5)
            group.check()
            output.write_bytes(b"display")

        with patch.object(server.studio_previews, "build_result", side_effect=build) as make:
            self.assertEqual(self.client.post(path).json()["status"], "queued")
            self.assertTrue(entering.wait(5))
            self.assertTrue(server.health()["busy"])
            self.assertEqual(self.client.post(path).json()["progress"], 31)
            self.assertEqual(self.client.get(path).json()["status"], "running")
            self.assertEqual(self.client.get(path.rsplit("/",1)[0]).json()["preview_build"]["progress"], 31)
            self.assertEqual(self.client.post(path + "/cancel").json()["status"], "cancelling")
            ready.set()
            server.preview_worker.submit(lambda:None).result(5)
            self.assertEqual(make.call_count, 1)
            self.assertFalse(server.health()["busy"])
            self.assertIsNone(self.client.get(path).json()["preview"])
            self.assertNotIn("preview_path", job)
            self.assertEqual(self.client.post(path).status_code, 200)
            server.preview_worker.submit(lambda:None).result(5)
        self.assertEqual(self.client.get(self.client.get(path).json()["preview"]).content, b"display")
        self.assertEqual(master.read_bytes(), b"finished video")
        _, history, warning = server.studio_storage.open_history(server.STATE_FILE, self.root)
        self.assertFalse(warning)
        self.assertFalse(history[job["id"]]["preview_deferred"])
        self.assertEqual(Path(history[job["id"]]["preview_path"]).read_bytes(), b"display")

    def test_queued_result_preview_cancels_without_waiting_for_source_preview(self):
        job, master, path = self.display_job()
        block = threading.Event()
        with patch.object(server.studio_previews, "build_result") as make:
            running = server.preview_worker.submit(block.wait, 10)
            try:
                self.assertEqual(self.client.post(path).json()["status"], "queued")
                self.assertEqual(self.client.post(path + "/cancel").json()["status"], "idle")
                self.assertNotIn(job["id"], server.playback_runners)
                self.assertNotIn(job["id"], server.preview_futures)
                self.assertEqual(master.read_bytes(), b"finished video")
            finally:
                block.set()
                running.result(5)
            make.assert_not_called()

    def test_preview_rebuild_rejects_changed_and_foreign_masters(self):
        job, master, path = self.display_job()
        master.write_bytes(b"new file")
        with patch.object(server.studio_previews, "build_result") as make:
            self.assertEqual(self.client.post(path).status_code, 200)
            server.preview_worker.submit(lambda:None).result(5)
            self.assertTrue(self.client.get(path).json()["error"])
            self.assertEqual(job["status"], "done")
            job["result_path"] = str(self.outputs / "unowned.mp4")
            self.assertEqual(self.client.post(path).status_code, 404)
            make.assert_not_called()

    def test_close_guard_remains_busy_while_pause_is_not_durable(self):
        job = self.submit(self.upload())
        with patch.object(server, "persist", side_effect=lambda: self.assertTrue(server.health()["busy"])):
            with server.mutex:
                server.commit_transition(job, status="paused")
        self.assertFalse(server.health()["busy"])

    def test_history_patch_merges_fields_and_cleanup_preserves_favorite(self):
        item = self.upload()
        job = self.submit(item)
        self.render_image(job)
        url = "/api/jobs/" + job["id"]
        self.assertTrue(self.client.patch(url, json={"favorite": True}).json()["favorite"])
        renamed = self.client.patch(url, json={"name": "  样片  "}).json()
        self.assertEqual(renamed["name"], "样片")
        self.assertTrue(renamed["favorite"])
        preview = self.client.post("/api/cache/preview", json={"include_results": True}).json()
        self.assertEqual(preview["items"], [])
        self.assertEqual(self.client.patch(url, json={"favorite": False}).json()["name"], "样片")
        for fields in ({}, {"name": None}, {"favorite": None}, {"name": "a", "id": "b"}):
            self.assertEqual(self.client.patch(url, json=fields).status_code, 422)

    def test_clean_requires_exact_preview_and_no_hidden_deletes(self):
        item = self.upload()
        job = self.submit(item)
        self.client.post("/api/jobs/" + job["id"] + "/cancel")
        orphan = self.outputs / ("f" * 32) / "work"
        orphan.mkdir(parents=True)
        (orphan / "part.nut").write_bytes(b"retain")
        upload = self.uploads / ("b" * 32)
        upload.mkdir()
        (upload / "source.png").write_bytes(b"retain")
        preview = self.client.post("/api/cache/preview", json={"include_results": True}).json()
        self.assertEqual(preview["protected_orphans"], 2)
        self.assertEqual([(r["id"], r["record_only"]) for r in preview["items"]], [(job["id"], True)])
        self.assertEqual(self.client.post("/api/cache/cleanup", json={"include_results": True}).status_code, 409)
        request = {"include_results": True, "preview_token": preview["preview_token"]}
        with patch.object(server, "persist", side_effect=OSError("disk full")):
            self.assertEqual(self.client.post("/api/cache/cleanup", json=request).status_code, 507)
        self.assertIn(job["id"], server.jobs)
        self.assertEqual(self.client.post("/api/cache/cleanup", json=request).status_code, 200)
        self.assertNotIn(job["id"], server.jobs)
        self.assertTrue((orphan / "part.nut").is_file())
        self.assertTrue((upload / "source.png").is_file())

    def test_recovery_preserves_bad_index_and_never_replays_backup(self):
        item = self.upload()
        job = self.submit(item)
        server.persist()
        state = server.STATE_FILE
        data = json.loads(state.read_text(encoding="utf8"))
        data["jobs"].append({**data["jobs"][0], "id": "a" * 32, "work_path": "outside/work"})
        state.write_text(json.dumps(data), encoding="utf8")
        with self.assertLogs(level="WARNING"):
            assets, jobs, warning = server.studio_storage.open_history(state, self.root)
        self.assertIn(job["id"], jobs)
        self.assertEqual(len(jobs), 1)
        self.assertIn("隔离", warning)
        state.write_text("{", encoding="utf8")
        with self.assertLogs(level="WARNING"):
            assets, jobs, warning = server.studio_storage.open_history(state, self.root)
        self.assertIn("备份", warning)
        self.assertIn(item["id"], assets)
        self.assertIn(job["id"], jobs)
        with patch.object(server, "storage_warning", warning), patch.object(server, "submit_queued") as submit:
            with TestClient(server.api) as client:
                self.assertEqual(client.get("/api/options").json()["storage_warning"], warning)
                self.assertEqual(client.post("/api/jobs", json={"asset_id": item["id"]}).status_code, 503)
                self.assertEqual(client.post("/api/cache/cleanup", json={}).status_code, 503)
                self.assertEqual(client.get(item["url"]).status_code, 200)
            submit.assert_not_called()
            with self.assertRaises(OSError):
                server.persist()
        self.assertEqual(state.read_text(encoding="utf8"), "{")

    def test_requeued_ticket_cannot_jump_ahead(self):
        item = self.upload()
        gate = threading.Event()
        started = []
        def render(jid, *_):
            started.append(jid)
            server.jobs[jid]["status"] = "done"
        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(server, "worker", pool), patch.object(server, "render", side_effect=render):
            pool.submit(gate.wait, 5)
            try:
                a, b = [self.client.post("/api/jobs", json={"asset_id": item["id"]}).json()["id"] for _ in range(2)]
                self.client.post(f"/api/jobs/{a}/pause").raise_for_status()
                self.client.post(f"/api/jobs/{a}/resume").raise_for_status()
                self.assertEqual([j["id"] for j in self.client.get("/api/jobs").json()["active"]], [b, a])
            finally:
                gate.set()
            pool.submit(lambda: None).result(timeout=5)
        self.assertEqual(started, [b, a])

    def test_queue_rejects_uncommitted_pause_resume_and_cancel(self):
        item = self.upload()
        job = self.submit(item)
        url = "/api/jobs/" + job["id"]
        for action, expected in (("pause", "queued"), ("cancel", "queued"), ("resume", "paused")):
            if action == "resume":
                self.client.post(url + "/pause").raise_for_status()
            with patch.object(server, "persist", side_effect=OSError("disk full")), patch.object(server.worker, "submit") as submit:
                self.assertEqual(self.client.post(url + "/" + action).status_code, 507)
                submit.assert_not_called()
            self.assertEqual(job["status"], expected)
            self.assertEqual(server.studio_storage.load(server.STATE_FILE, self.root)[1][job["id"]]["status"], expected)

    def test_poll_progress_omits_heavy_data_but_done_and_detail_are_complete(self):
        item = self.upload()
        item.update(kind="video", duration=4)
        job = self.submit(item)
        url = f"/api/jobs/{job['id']}"
        job.update(log="diagnostics", progress=37, metrics={"frames": 9})
        with patch.object(studio_cache, "checkpoint_coverage", side_effect=AssertionError("poll touched disk")):
            for status in ("queued", "running", "pausing", "cancelling"):
                job["status"] = status
                brief = self.client.get(url + "?poll=1").json()
                self.assertEqual((brief["asset_id"], brief["status"], brief["progress"]), (item["id"], status, 37))
                self.assertFalse(set(brief) & {"runtime", "settings", "metrics", "log", "coverage"})
        self.assertEqual(self.client.get(url).json()["log"], "diagnostics")
        for status in ("done", "paused", "cancelled", "error"):
            job["status"] = status
            self.assertEqual(self.client.get(url + "?poll=1").json(), self.client.get(url).json())

    def test_compact_coverage_joins_only_touching_source_ranges(self):
        item = self.upload()
        item.update(kind="video", duration=20)
        job = self.submit(item)
        work = self.outputs / job["id"] / "work"
        work.mkdir(parents=True)
        spans = []
        for n in range(12):
            path = work / f"seg-{n:03}.nut"
            path.touch()
            spans.append(dict(path=path.name, start=n, end=n+1, source_start=n+2,
                              source_end=n+3, frames=8, completed=n != 6))
        spans.append({**spans[0], "path": "../external.nut", "source_start": 20, "source_end": 21})
        (work.parent / "external.nut").touch()
        (work / "checkpoint.json").write_text(json.dumps({"segments": spans}))
        self.assertEqual(len(studio_cache.checkpoint_coverage(work)["ranges"]), 11)
        (work / "seg-001.nut").unlink()
        payload = {"asset_id": item["id"]}
        full = self.client.post("/api/cache/lookup", json=payload).json()
        self.assertEqual(len(full["ranges"]), 10)
        compact = self.client.post("/api/cache/lookup?compact=1", json=payload).json()
        self.assertEqual(compact["ranges"], [{"source_start": 2., "source_end": 3.},
                                            {"source_start": 4., "source_end": 8.},
                                            {"source_start": 9., "source_end": 14.}])
        self.assertEqual({k:v for k, v in full.items() if k != "ranges"},
                         {k:v for k, v in compact.items() if k != "ranges"})

    def test_video_upload_computes_hash_in_copy_pass_and_detects_later_edit(self):
        data = b"frame" * 250000 + b"end"
        info = dict(w=640, h=360, duration=1, fps=30, video_codec="h264")
        with patch.object(server.nr_video, "probe", return_value=info), \
                patch.object(studio_cache, "digest_file", side_effect=AssertionError("upload reread its file")):
            response = self.client.post("/api/upload", files={"file": ("v.mp4", data, "video/mp4")})
            self.assertEqual(response.status_code, 200, response.text)
            item = server.assets[response.json()["id"]]
            self.assertEqual(studio_cache.source_fingerprint(item), hashlib.sha256(data).hexdigest())
        Path(item["path"]).write_bytes(b"changed")
        self.assertEqual(studio_cache.source_fingerprint(item), hashlib.sha256(b"changed").hexdigest())

    def test_streamed_index_does_not_publish_failed_serialization(self):
        item = self.upload()
        job = self.submit(item)
        before = server.STATE_FILE.read_bytes()
        backup = server.STATE_FILE.with_suffix(".json.bak")
        prior = backup.read_bytes()
        job["bad_value"] = object()
        with self.assertRaises(TypeError):
            server.persist()
        self.assertEqual(server.STATE_FILE.read_bytes(), before)
        self.assertEqual(backup.read_bytes(), prior)
        self.assertFalse(server.STATE_FILE.with_suffix(".json.tmp").exists())

    def test_encoder_checks_confirm_concurrent_failures_alone(self):
        calls = []
        def probe(codec):
            calls.append(codec)
            return codec != "h264_nvenc" or calls.count(codec) > 1
        with patch.object(server, "check_nvenc", side_effect=probe):
            result = server.probe_encoders()
        self.assertTrue(all(result.values()))
        self.assertEqual(calls.count("h264_nvenc"), 2)
        self.assertEqual(calls.count("av1_nvenc"), 1)

    def test_history_list_and_health_do_not_wait_for_checkpoint_io(self):
        item = self.upload()
        item.update(kind="video", duration=2)
        job = self.submit(item)
        with patch.object(studio_cache, "checkpoint_coverage", side_effect=AssertionError("history must be a summary")):
            summary = self.client.get("/api/jobs").json()["jobs"][0]
            for key in ("log", "coverage", "metrics", "runtime"):
                self.assertNotIn(key, summary)
            self.assertEqual(summary["asset"]["id"], item["id"])
        with ThreadPoolExecutor(max_workers=1) as pool:
            with server.mutex:
                self.assertTrue(pool.submit(server.health).result(timeout=.4)["busy"])
        self.assertIn("coverage", self.client.get("/api/jobs/" + job["id"]).json())

    def test_invalid_audio_and_empty_selection_rejected_before_gpu(self):
        item = self.upload()
        item.update(kind="video", duration=.2, video_codec="av1", audio_codecs=["opus", "aac"])
        payload = {"asset_id": item["id"], "container": "webm", "codec": "av1_svt"}
        times = {"frames": [{"source_time": t} for t in [0, .1, .125, .175]]}
        with patch.object(server, "source_timeline_window", return_value=times), patch.object(server.GPU, "prepare") as prepare:
            for changes in ({"audio": "aac"}, {"audio": "copy"},
                            {"job_kind": "clip", "clip_start": .05, "clip_duration": .05}):
                self.assertEqual(self.client.post("/api/jobs", json={**payload, **changes}).status_code, 400)
            prepare.assert_not_called()
            self.assertEqual(self.client.get(item["url"] + "/timeline").json(), times)
        self.assertEqual(self.submit(item, audio="copy", container="webm", codec="av1_svt", preserve_media=False)["status"], "queued")

    def test_queue_accepts_other_work_and_reports_order(self):
        item = self.upload()
        first = self.submit(item, intensity=.5)
        second = self.submit(item, intensity=.7)
        self.assertEqual(self.client.get(f"/api/jobs/{first['id']}").json()["queue_position"], 1)
        self.assertEqual(self.client.get(f"/api/jobs/{second['id']}").json()["queue_position"], 2)
        self.assertEqual(self.client.post(f"/api/jobs/{second['id']}/pause").json()["status"], "paused")
        with patch.object(server.worker, "submit") as enqueue:
            self.assertEqual(self.client.post(f"/api/jobs/{second['id']}/resume").json()["status"], "queued")
            enqueue.assert_called_once()
        self.assertEqual(self.client.post(f"/api/jobs/{second['id']}/cancel").json()["status"], "cancelled")
        with patch.object(server, "ProcessGroup") as process:
            server.run_queued(second["id"])
            process.assert_not_called()

    def test_real_serial_executor_runs_jobs_in_submission_order(self):
        item = self.upload(); entered = threading.Event(); release = threading.Event(); order = []
        def render(jid, settings, asset, selection):
            order.append(jid); server.jobs[jid]["status"] = "running"
            if len(order) == 1:
                entered.set(); release.wait(3)
            server.jobs[jid]["status"] = "done"
        with ThreadPoolExecutor(max_workers=1) as worker, patch.object(server, "worker", worker), patch.object(server, "render", side_effect=render):
            first = self.client.post("/api/jobs", json={"asset_id": item["id"], "intensity": .5}).json()["id"]
            self.assertTrue(entered.wait(2))
            second = self.client.post("/api/jobs", json={"asset_id": item["id"], "intensity": .7}).json()["id"]
            self.assertEqual(order, [first])
            self.assertEqual(server.jobs[second]["status"], "queued")
            release.set()
            worker.submit(lambda: None).result(timeout=3)
        self.assertEqual(order, [first, second])

    def test_restart_preserves_queue_and_pauses_interrupted_video(self):
        item = self.upload(); item.update(kind="video", duration=30)
        waiting = self.submit(item, intensity=.5)
        running = self.submit(item, intensity=.7); running["status"] = "running"
        server.persist()
        _, recovered = server.studio_storage.load(server.STATE_FILE, self.root)
        self.assertEqual(recovered[waiting["id"]]["status"], "queued")
        self.assertEqual(recovered[running["id"]]["status"], "paused")
        self.assertTrue(recovered[running["id"]]["resumable"])

    def test_video_pause_is_cooperative_and_checkpoint_survives_cleanup(self):
        item = self.upload(); item.update(kind="video", duration=30)
        job = self.submit(item); job["status"] = "running"
        work = self.outputs / job["id"] / "work"; work.mkdir(parents=True)
        (work / "part.mkv").write_bytes(b"completed segment")
        (work / "checkpoint.json").write_text(json.dumps({"render_key": job["nr_key"], "segments": [
            {"path": "part.mkv", "start": 0, "end": 10, "source_start": 0, "source_end": 10, "frames": 240, "completed": True}]}))
        paused = self.client.post(f"/api/jobs/{job['id']}/pause").json()
        self.assertEqual(paused["status"], "pausing")
        self.assertTrue((self.outputs / job["id"] / "pause.request").is_file())
        job["status"] = "paused"
        self.clean_cache({"include_results": True})
        self.assertTrue((work / "part.mkv").is_file())
        self.assertEqual(self.client.get(f"/api/jobs/{job['id']}").json()["coverage"][0]["frames"], 240)

    def test_pause_before_first_numeric_progress_remains_resumable(self):
        item = self.upload(); item.update(kind="video", duration=1, fps=12)
        job = self.submit(item); job["progress"] = None
        work = self.outputs / job["id"] / "work"
        work.mkdir(parents=True)
        partial = work / "doubled.partial.nut"
        partial.write_bytes(b"incomplete interpolation")
        segment = work / "segment.nut"
        segment.write_bytes(b"finished segment")
        process = SimpleNamespace(stdout=io.StringIO('NRSTATE {"status":"paused","completed_frames":0}\n'), wait=lambda: 75)
        group = SimpleNamespace(start=Mock(return_value=process), check=lambda: None, close=Mock())
        with patch.object(server, "ProcessGroup", return_value=group):
            server.run_queued(job["id"])
        result = self.client.get(f"/api/jobs/{job['id']}").json()
        self.assertEqual(result["status"], "paused", result)
        self.assertEqual(result["progress"], 0)
        self.assertTrue(result["resumable"])
        self.assertFalse(partial.exists())
        self.assertEqual(segment.read_bytes(), b"finished segment")

    def test_pause_resume_worker_with_finished_history_and_null_timestamps(self):
        item = self.upload(); done = self.submit(item); self.render_image(done)
        second = self.submit(item, intensity=.7)
        self.assertEqual(self.client.post(f"/api/jobs/{second['id']}/pause").json()["status"], "paused")
        with patch.object(server.worker, "submit"):
            response = self.client.post(f"/api/jobs/{second['id']}/resume")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(second["finished_at"])
        self.assertEqual(len(self.render_image(second)), 1)
        self.assertEqual(second["status"], "done")
        # Old/null metadata must also remain safe for history and cache views.
        second["created_at"] = None
        self.assertEqual(self.client.get("/api/jobs").status_code, 200)
        self.assertEqual(self.client.get("/api/diagnostics").status_code, 200)

    def test_checkpoint_digest_reuses_an_unchanged_hard_link_and_rechecks_damage(self):
        source, alias = self.root / "original.nut", self.root / "alias.nut"
        source.write_bytes(b"valid payload")
        os.link(source, alias)
        read = Mock(wraps=studio_cache.digest_file)
        check = studio_cache.CheckpointDigests(read)
        expected = check(source)
        self.assertEqual(check(alias), expected)
        self.assertEqual(read.call_count, 1)

        stamp = source.stat()
        alias.write_bytes(b"broken packet")
        os.utime(alias, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
        self.assertNotEqual(check(source), expected)
        self.assertEqual(read.call_count, 2)
        self.assertNotEqual(studio_cache.CheckpointDigests(read)(source), expected)
        self.assertEqual(read.call_count, 3)

    def test_checkpoint_clone_validates_hashes_and_owns_new_files(self):
        source, target = self.root / "one", self.root / "two"
        source.mkdir(); payload = source / "segments/part.mkv"; payload.parent.mkdir(); payload.write_bytes(b"valid")
        checkpoint = {"render_key": "internal", "application_render_key": "expected", "segments": [
            {"path": "segments/part.mkv", "start": 0, "end": 1, "completed": True, "sha256": studio_cache.digest_file(payload)}]}
        (source / "checkpoint.json").write_text(json.dumps(checkpoint))
        self.assertFalse(studio_cache.clone_work(source, target, "wrong"))
        self.assertTrue(studio_cache.clone_work(source, target, "expected"))
        payload.unlink()
        self.assertEqual((target / "segments/part.mkv").read_bytes(), b"valid")

    def test_timeline_endpoint_returns_nearest_bounded_pts_window(self):
        item = self.upload(); item.update(kind="video", duration=10)
        job = self.submit(item)
        work = self.outputs / job["id"] / "work"; work.mkdir(parents=True)
        (work / "frame-map.json").write_text(json.dumps({"source_times": [5, 5.04, 5.11, 5.15],
            "result_times": [0, .04, .11, .15], "actual_start": 5, "timing": "preserve"}))
        response = self.client.get(f"/api/jobs/{job['id']}/timeline", params={"time": 5.105, "count": 1}).json()
        self.assertEqual(response["frames"], [{"index": 2, "source_time": 5.11, "result_time": .11}])
        self.assertTrue(response["exact"])

    def test_diagnostics_are_path_free_and_self_test_is_a_real_uncached_video_job(self):
        item = self.upload(); job = self.submit(item)
        job.update(metrics={"render_wall_ms": 12}, validation={"passed": True})
        diagnostic = self.client.get("/api/diagnostics").json()
        self.assertEqual(diagnostic["recent_jobs"][0]["metrics"]["render_wall_ms"], 12)
        self.assertNotIn(str(self.root), json.dumps(diagnostic))
        def fixture(folder, ffmpeg, probe):
            folder.mkdir(); path = folder / "source.mp4"; path.write_bytes(b"fixture")
            asset = dict(id=folder.name, name="test.mp4", kind="video", path=str(path), url=f"/api/assets/{folder.name}",
                         width=320, height=180, duration=1, fps=12, bytes=7, diagnostic=True, created_at=time.time())
            studio_cache.source_fingerprint(asset)
            return asset
        with patch.object(server.studio_diagnostics, "create_self_test_asset", side_effect=fixture), patch.object(server.worker, "submit"):
            result = self.client.post("/api/diagnostics/self-test")
        self.assertEqual(result.status_code, 200, result.text)
        created = server.jobs[result.json()["id"]]
        self.assertTrue(created["diagnostic"])
        self.assertTrue(created["resume_supported"])
        self.assertEqual(created["settings"]["codec"], "h264_cpu")

    def test_hdr_source_proxy_is_queued_without_blocking_upload_and_preserves_raw_asset(self):
        info = dict(w=320, h=180, duration=1, fps=12, frames=12, trc="smpte2084", primaries="bt2020", video_codec="hevc")
        with patch.object(server.nr_video, "probe", return_value=info), patch.object(server.preview_worker, "submit") as submit:
            started = time.monotonic()
            response = self.client.post("/api/upload", files={"file": ("hdr.mp4", b"high precision source", "video/mp4")})
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json(); aid = item["id"]
        self.assertLess(time.monotonic() - started, .5)
        submit.assert_called_once()
        self.assertEqual(item["preview_status"], "preparing"); self.assertIsNone(item["preview_url"])
        server.assets[aid]["created_at"] = 0
        self.clean_cache({"include_results": True})
        raw = Path(server.assets[aid]["path"])
        self.assertEqual(raw.read_bytes(), b"high precision source")
        def build(asset, uploads, runner, nvenc, progress):
            proxy = uploads / aid / "source_preview.mp4"; proxy.write_bytes(b"SDR display proxy")
            return dict(preview_status="ready", source_preview_path=str(proxy), preview_url=f"/api/assets/{aid}/preview")
        group = SimpleNamespace(check=lambda: None, close=Mock())
        with patch.object(server, "ProcessGroup", return_value=group), patch.object(server.studio_previews, "build", side_effect=build):
            server.prepare_source_preview(aid)
        ready = self.client.get(f"/api/assets/{aid}/info").json()
        self.assertEqual(ready["preview_status"], "ready"); self.assertNotIn("source_preview_path", ready)
        self.assertEqual(self.client.get(ready["preview_url"]).content, b"SDR display proxy")
        self.assertEqual(self.client.get(ready["url"]).content, b"high precision source")
        recovered_assets, _ = server.studio_storage.load(server.STATE_FILE, self.root)
        self.assertEqual(Path(recovered_assets[aid]["source_preview_path"]).parent.resolve(), raw.parent.resolve())
        group.close.assert_called_once()
        self.assertNotIn(aid, server.source_preview_queued)

    def test_failed_source_preview_can_retry_and_missing_proxy_recovers_as_preparing(self):
        item = self.upload(); item.update(kind="video", duration=1, fps=12, transfer="smpte2084", preview_status="preparing")
        group = SimpleNamespace(check=lambda: None, close=Mock())
        with patch.object(server, "ProcessGroup", return_value=group), patch.object(server.studio_previews, "build", side_effect=RuntimeError("fixture failure")):
            server.prepare_source_preview(item["id"])
        self.assertEqual(item["preview_status"], "failed")
        with patch.object(server.preview_worker, "submit") as submit:
            response = self.client.post(f"/api/assets/{item['id']}/preview")
        self.assertEqual(response.json()["preview_status"], "preparing")
        submit.assert_called_once()
        item.update(preview_status="ready", preview_url=f"/api/assets/{item['id']}/preview",
                    source_preview_path=str(self.uploads / item["id"] / "source_preview.mp4"))
        server.persist()
        recovered, _ = server.studio_storage.load(server.STATE_FILE, self.root)
        self.assertEqual(recovered[item["id"]]["preview_status"], "preparing")
        self.assertIsNone(recovered[item["id"]]["preview_url"])

    def test_source_scan_progress_is_indeterminate_with_real_counts(self):
        hashed = server.progress_values('NRINFO {"phase":"source_hash","bytes":1048576,"total_bytes":2097152}')
        self.assertEqual(hashed["phase"], "analyzing"); self.assertIsNone(hashed["progress"])
        self.assertIn("1.0 / 2.0 MiB", hashed["message"])
        scanned = server.progress_values('NRINFO {"phase":"timeline_scan","frames_scanned":120,"source_seconds":4}')
        self.assertIsNone(scanned["progress"]); self.assertEqual(scanned["source_frames_scanned"], 120)
        self.assertIn("120 帧", scanned["message"])

    def test_video_runtime_validation_requires_real_evaluation_and_profile_survives_exact_reuse(self):
        item = self.upload(); item.update(kind="video", duration=1, fps=12)
        def complete(job, evaluated):
            folder = self.outputs / job["id"]
            def start(command, **kwargs):
                def wait():
                    if "--work-dir" in command:
                        (folder / "result.mp4").write_bytes(b"video fixture")
                        work = folder / "work"; work.mkdir(exist_ok=True)
                        (work / "checkpoint.json").write_text(json.dumps({"segments": [], "total_frames": 12,
                            "metrics": {"nr_evaluated_frames": evaluated, "frames": 12},
                            "output": {"hdr_mode": "sdr", "codec": "h264_cpu"}}))
                    else:
                        Path(command[-1]).write_bytes(b"thumbnail fixture")
                    return 0
                return SimpleNamespace(stdout=io.StringIO("done\n"), wait=wait)
            group = SimpleNamespace(start=start, check=lambda: None, close=Mock())
            with patch.object(server, "ProcessGroup", return_value=group), patch.object(server.nr_video, "probe",
                    return_value={"w": 80, "h": 60, "frames": 12, "trc": "bt709"}):
                server.run_queued(job["id"])
            self.assertEqual(job["status"], "done", job)
        replay = self.submit(item, codec="h264_cpu", bit_depth=8, intensity=.5)
        complete(replay, 0)
        server.GPU.mark_verified.assert_not_called(); server.GPU.mark_continuous_verified.assert_not_called()
        actual = self.submit(item, codec="h264_cpu", bit_depth=8, intensity=.7)
        complete(actual, 12)
        server.GPU.mark_verified.assert_called_once(); server.GPU.mark_continuous_verified.assert_called_once()
        self.assertEqual(actual["output_profile"]["hdr_mode"], "sdr")
        server.GPU.mark_verified.reset_mock(); server.GPU.mark_continuous_verified.reset_mock()
        exact = self.submit(item, codec="h264_cpu", bit_depth=8, intensity=.7)
        with patch.object(server, "ProcessGroup") as process:
            server.run_queued(exact["id"])
            process.assert_not_called()
        self.assertEqual(exact["output_profile"], actual["output_profile"])
        server.GPU.mark_verified.assert_not_called(); server.GPU.mark_continuous_verified.assert_not_called()

    def test_source_preview_restart_requeues_and_shutdown_cancels_owned_work(self):
        item = self.upload(); item.update(kind="video", preview_status="preparing", preview_url=None)
        group = Mock()
        async def lifecycle():
            async with server.lifespan(server.api):
                server.source_preview_runners[item["id"]] = group
                self.assertIn(item["id"], server.source_preview_queued)
        with patch.object(server.preview_worker, "submit") as submit, patch.object(server.preview_worker, "shutdown"), \
                patch.object(server.worker, "shutdown"):
            asyncio.run(lifecycle())
        submit.assert_called_once()
        group.cancel.assert_called_once()
        self.assertTrue(server.source_preview_cancellation[item["id"]].is_set())

    @unittest.skipUnless(os.name == "nt", "Windows cache junction protection")
    def test_resume_and_cache_eviction_never_follow_a_work_junction(self):
        import _winapi
        item = self.upload(); item.update(kind="video", duration=1, fps=12)
        job = self.submit(item); job["status"] = "paused"
        folder = self.outputs / job["id"]; folder.mkdir()
        private = self.root / "private/nr/segment-000000"; private.mkdir(parents=True)
        sentinel = private / "data.bin"; sentinel.write_bytes(b"user data")
        work = folder / "work"
        _winapi.CreateJunction(str(self.root / "private"), str(work))
        try:
            self.assertEqual(self.client.post(f"/api/jobs/{job['id']}/resume").status_code, 409)
            server.trim_video_model_cache()
            self.assertEqual(sentinel.read_bytes(), b"user data")
        finally:
            work.rmdir()


if __name__ == "__main__":
    unittest.main()
