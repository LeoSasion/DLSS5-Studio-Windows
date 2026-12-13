"""End-to-end checks with tiny generated masters and no foreground windows."""
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from fastapi.testclient import TestClient
from PIL import Image
import nr_video
import studio_sequence as sequence
import studio_server as server
import studio_vram


class BudgetTests(unittest.TestCase):
    def test_uses_selected_adapter_and_actual_stages(self):
        gpu = SimpleNamespace(selection=SimpleNamespace(name="Second GPU", adapter=1, luid="other"),
                              enumerate_fn=lambda: [dict(index=0, luid="primary", vram_mb=65536),
                                                    dict(index=1, luid="other", vram_mb=2048)])
        item = dict(kind="video", width=1920, height=1080)
        settings = server.Settings(asset_id="fixture", size="4K (3840×2160)", motion=True, codec="hevc_nvenc",
                                   frame_interpolation=True, stability=.4)
        before = settings.model_dump()
        info = studio_vram.estimate(item, settings, gpu)
        self.assertEqual(info["total_mb"], 2048)
        self.assertTrue(info["warning"])
        stages = [s["name"] for s in info["stages"]]
        for name in ("补帧", "显卡编码", "运动估计", "时序稳定", "超分辨率"):
            self.assertIn(name, stages)
        self.assertEqual(before, settings.model_dump())
        settings.render_scale = .5
        self.assertLess(studio_vram.estimate(item, settings, gpu)["estimated_mb"], info["estimated_mb"])
        gpu.selection = None
        settings.job_kind = "frame"
        frame = studio_vram.estimate(item, settings, gpu)
        self.assertIsNone(frame["total_mb"])
        self.assertNotIn("补帧", [s["name"] for s in frame["stages"]])


@unittest.skipUnless(nr_video.find_tool("ffmpeg") and nr_video.find_tool("ffprobe"), "FFmpeg required")
class SequenceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.jid = uuid.uuid4().hex
        self.url = f"/api/jobs/{self.jid}/sequence"
        self.folder = root / "ui_out" / self.jid
        self.folder.mkdir(parents=True)
        (root / "uploads").mkdir()
        self.source = self.folder / "result.mkv"
        self.job = dict(id=self.jid, status="done", result_path=str(self.source), asset_id="fixture",
                        resume_supported=True)
        pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown)
        state = patch.multiple(server, ROOT=root, OUTPUTS=self.folder.parent, UPLOADS=root / "uploads",
                               jobs={self.jid: self.job}, assets={}, sequences={}, sequence_runners={},
                               sequence_downloads=set(), storage_warning=None, sequence_worker=pool,
                               shutdown_requested=threading.Event())
        state.start()
        self.addCleanup(state.stop)
        self.client = TestClient(server.api)
        self.addCleanup(self.client.close)

    def make(self, transfer="bt709", rgb=False):
        hdr = transfer != "bt709"
        pix = "gbrp16le" if rgb else "yuv420p10le" if hdr else "yuv420p"
        primary = "bt2020" if hdr else "bt709"
        matrix = "0" if rgb else "bt2020nc" if hdr else "bt709"
        filters = (f"setpts=N+gte(N\\,2),format={pix},setparams=color_primaries={primary}"
                   f":color_trc={transfer}:colorspace={matrix}:range={'pc' if rgb else 'tv'}")
        command = [nr_video.find_tool("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i",
                   "testsrc2=s=128x80:r=25:d=0.16", "-vf", filters,
                   "-fps_mode", "passthrough", "-c:v", "ffv1", str(self.source)]
        subprocess.run(command, check=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.job["result_sha256"] = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def finish(self):
        for _ in range(300):
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200, response.text)
            state = response.json()
            if state["status"] not in {"running", "cancelling"}:
                return state
            time.sleep(.025)
        self.fail("Sequence export did not finish")

    def generate(self, depth="auto"):
        response = self.client.post(self.url + "?depth=" + depth)
        self.assertEqual(response.status_code, 200, response.text)
        status = self.finish()
        self.assertEqual(status["status"], "done", status)
        self.assertEqual(status["total"], 4)
        self.assertNotIn("folder", status)
        return status

    def test_vfr_zip_recovery_and_master_integrity(self):
        self.make()
        self.assertEqual(self.client.get(self.url).json()["status"], "idle")
        state = self.generate()
        self.assertEqual(state["reused"], 0)
        response = self.client.get(state["download"])
        self.assertEqual(response.status_code, 200)
        self.assertFalse(server.sequence_downloads)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual(len(archive.namelist()), 5)
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["time_base"], "1/1000")
            self.assertEqual([f["pts"] for f in manifest["frames"]], [0, 40, 120, 160])
            for record in manifest["frames"]:
                png = archive.read(record["file"])
                self.assertEqual(hashlib.sha256(png).hexdigest(), record["sha256"])
                self.assertEqual(png[24], 8)
                self.assertIn(b"cICP\x01\x0d\x00\x01", png)
                with Image.open(io.BytesIO(png)) as image:
                    image.verify()
        folder = server.sequences[self.jid]["folder"]
        (folder / sequence.filename(0)).unlink()
        (folder / sequence.filename(2)).write_bytes(b"broken")
        self.assertEqual(self.generate()["reused"], 2)
        self.assertEqual(self.generate()["reused"], 4)
        self.assertEqual(self.job["result_sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(self.client.get(self.url.rsplit("/", 1)[0] + "/download").content,
                         self.source.read_bytes())
        self.job["result_sha256"] = "0" * 64
        self.client.post(self.url)
        self.assertEqual(self.finish()["status"], "error")
        self.assertEqual(self.client.get(state["download"]).status_code, 409)

    def test_hdr_and_rgb(self):
        for trc, expected in [("smpte2084", 16), ("arib-std-b67", 18)]:
            with self.subTest(transfer=trc):
                self.make(trc)
                self.client.post(self.url + "?depth=8")
                self.assertEqual(self.finish()["status"], "error")
                status = self.generate()
                self.assertEqual(status["bit_depth"], 16)
                folder = server.sequences[self.jid]["folder"]
                data = (folder / sequence.filename(0)).read_bytes()
                self.assertEqual(data[24], 16)
                self.assertIn(b"cICP" + bytes((9, expected, 0, 1)), data)
        self.make(rgb=True)
        self.assertEqual(self.generate("16")["bit_depth"], 16)

    def test_cancel_protects_results_and_allows_retry(self):
        self.make()
        waiting, resume = threading.Event(), threading.Event()
        save_frame = sequence.save_frame

        def hold(*args):
            save_frame(*args)
            waiting.set()
            resume.wait(4)

        with patch.object(sequence, "save_frame", side_effect=hold):
            self.client.post(self.url)
            try:
                self.assertTrue(waiting.wait(4))
                self.assertTrue(server.health()["busy"])
                self.assertIn(self.jid, server.cleanup_scope(server.Cleanup(include_results=True))[1])
                self.assertEqual(self.client.post(self.url).json()["status"], "running")
                self.assertEqual(self.client.post(self.url + "/cancel").json()["status"], "cancelling")
            finally:
                resume.set()
            self.assertEqual(self.finish()["status"], "cancelled")
        self.assertEqual(self.job["status"], "done")
        self.assertEqual(self.generate()["reused"], 1)

    def test_foreign_master_and_invalid_depth(self):
        self.make()
        self.assertEqual(self.client.post(self.url + "?depth=10").status_code, 422)
        other = self.folder.parent / uuid.uuid4().hex
        other.mkdir()
        foreign = other / self.source.name
        foreign.write_bytes(self.source.read_bytes())
        self.job["result_path"] = str(foreign)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        self.assertEqual(list(other.iterdir()), [foreign])


if __name__ == "__main__":
    unittest.main()
