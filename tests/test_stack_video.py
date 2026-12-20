"""Run the real decoder, checkpoints and exporter against an observable CPU NR stand-in."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import nr_video
from process_runner import ProcessGroup
import video_pipeline as vp


ENGINE = r"""
import hashlib, json, sys
from pathlib import Path

root = Path(__file__).parent
def option(key, default=None):
    flag = "--nr-" + key
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default

w, h = map(int, option("in").split("x"))
depth = 8 if option("pixel-format") == "rgba64le" else 4
passes = [sys.argv[i+1].split(",") for i, arg in enumerate(sys.argv) if arg == "--nr-video-layer"]
if passes and ((root / "unavailable").exists() or (root / "fail-second").exists() and (root / "calls").exists()):
    print("NRSTACK_UNAVAILABLE: insufficient memory", file=sys.stderr)
    sys.exit(1)
raw = sys.stdin.buffer.read()
assert len(raw) % (w*h*depth) == 0
count = len(raw) // (w*h*depth)
if (root / "hold").exists() and option("preset") == "2":
    import time
    (root / "ready").touch()
    time.sleep(20)
out_w, out_h = int(option("width", w)), int(option("height", h))
output = bytearray(raw)
if (w, h) != (out_w, out_h):
    output = bytearray(out_w*out_h*count*depth)
for offset in range(0, len(output), out_w*out_h*depth):
    output[offset] ^= int(option("preset"))
record = {"source":hashlib.sha256(raw).hexdigest(), "result":hashlib.sha256(output).hexdigest(), "passes":passes,
          "frames":count, "size":option("in"), "depth":depth, "width":option("width"),
          "model":int(option("preset")), "scale":float(option("render-scale")),
          "edge":option("edge-aware"), "cache":option("cache-key"), "dir":option("cache-dir")}
with (root / "calls").open("a") as calls:
    print(json.dumps(record), file=calls)
if option("cache-dir"):
    cache = Path(option("cache-dir"))
    cache.mkdir(exist_ok=True, parents=True)
    (cache / "model.nrvc").write_bytes(b"x" * 128)
if (root / "retry").exists() and option("preset") == "2":
    (root / "retry").unlink()
    sys.stdout.buffer.write(output + b"junk")
    print("NR cache identity mismatch: source or payload", file=sys.stderr)
    sys.exit(1)
if (root / "pause-once").exists():
    (root / "pause-once").rename(root / "pause")
if (root / "short").exists():
    del output[-1]
sys.stdout.buffer.write(output)
if passes:
    details = [dict(layer=i+1, preset=int(p[0]), frames=count, nr_evaluated_frames=count,
               cached_nr_frames=0, reset_count=1, wall_ms=2, gpu_stage_ms={"nr":.4},
               nr_width=int(w*float(p[9])), nr_height=int(h*float(p[9]))) for i,p in enumerate(passes)]
    if (root / "bad-layer").exists():
        details[-1]["frames"] -= 1
    print("NRMETRIC " + json.dumps(dict(frames=count, nr_evaluated_frames=count*len(passes), cached_nr_frames=0,
          stack_mode="resident", initialization_ms=7, wall_ms=9, stage_ms={"nr":3}, gpu_stage_ms={"nr":2},
          nr_layers=details)), file=sys.stderr)
    sys.exit(0)
if (root / "wrong-count").exists():
    count -= 1
print("NRMETRIC " + json.dumps({"frames":count, "nr_evaluated_frames":count, "cached_nr_frames":0,
      "stage_ms":{"nr":2}, "gpu_stage_ms":{"nr":1}, "reset_count":1}),file=sys.stderr)
"""


class StackVideoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="studio-stack-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.work = self.root / "work"
        self.engine = self.root / "probe.py"
        self.engine.write_text(ENGINE, encoding="utf-8")
        self.source = self.root / "source.mkv"
        self.out = self.root / "output.mkv"
        self.layers = [{"preset": model, "render_scale": scale, "edge_aware": scale < 1}
                       for model, scale in zip([1, 2, 3, 2, 1], [.5, .75, 1., .75, 1.])]
        self.ffmpeg, self.ffprobe = nr_video.find_tool("ffmpeg"), nr_video.find_tool("ffprobe")
        self.command(self.ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=8:d=2",
                     "-vf", "select=not(eq(n\,4))", "-fps_mode", "passthrough", "-c:v", "ffv1", self.source)
        capabilities = patch.object(vp.nvidia_video, "capabilities", return_value={"upscale": False, "interpolation": None})
        capabilities.start()
        self.addCleanup(capabilities.stop)

    def command(self, exe, *args):
        return subprocess.check_output([exe, "-v", "error", *map(str, args)], timeout=30, creationflags=vp.CREATE_FLAGS)

    def run_layers(self, layers, *extra):
        args = nr_video.build_parser().parse_args([
            "--in", str(self.source), "--out", str(self.out), "--exe", str(self.engine),
            "--work-dir", str(self.work), "--codec", "ffv1", "--nvidia-profile", "rtx40",
            "--resume", "--nr-cache-key", "model", "--render-key", "render", "--segment-seconds", "1",
            "--warmup-frames", "2", "--seam-seconds", ".25", "--pause-file", str(self.root / "pause"),
            "--nr-layers", json.dumps(layers), *extra])
        with contextlib.redirect_stdout(io.StringIO()):
            return vp.run_pipeline(args)

    def calls(self):
        return [json.loads(line) for line in (self.root / "calls").read_text().splitlines()]

    def checkpoint(self):
        return json.loads((self.work / "checkpoint.json").read_text(encoding="utf-8"))

    def test_one_to_five_real_raw_links_and_vfr_with_warmup_and_overlap(self):
        for n in range(1, 6):
            with self.subTest(n=n):
                self.assertEqual(self.run_layers(self.layers[:n]), 0)
                checkpoint = self.checkpoint()
                calls = self.calls()[-2*n:]
                for group in (calls[:n], calls[n:]):
                    self.assertEqual([row["model"] for row in group], [v["preset"] for v in self.layers[:n]])
                    self.assertEqual([row["scale"] for row in group], [v["render_scale"] for v in self.layers[:n]])
                    self.assertEqual(len({row["dir"] for row in group}), n)
                    for before, after in zip(group, group[1:]):
                        self.assertEqual(before["result"], after["source"])
                        self.assertEqual(after["depth"], 8)
                    self.assertEqual(group[0]["edge"], "1")
                self.assertEqual([row["frames"] for row in calls], [9]*n + [10]*n)
                metrics = checkpoint["metrics"]
                self.assertEqual(metrics["layers"], n)
                self.assertEqual(metrics["nr_evaluated_frames"], 19*n)
                self.assertEqual(metrics["engine_gpu_stage_ms"]["nr"], 2*n)
                self.assertEqual([x["frames"] for x in metrics["nr_layers"]], [19]*n)
                self.assertEqual(checkpoint["total_frames"], 15)
                self.assertFalse(list(self.work.glob("nr-layer-*")))
                def pts(path):
                    return self.command(self.ffprobe, "-select_streams", "v:0", "-show_entries",
                                        "frame=pts_time", "-of", "csv=p=0", path).splitlines()
                self.assertEqual(pts(self.out), pts(self.source))
        self.assertEqual(self.run_layers(self.layers), 0)
        self.assertEqual(len(self.calls()), 30)
        self.assertEqual(self.checkpoint()["metrics"]["reused_frames"], 15)

    def test_cache_keys_follow_upstream_composite_and_geometry_changes_only_once(self):
        rows = self.layers[:3]
        for strength in (.4, .65):
            rows[0]["detail"] = strength
            self.assertEqual(self.run_layers(rows, "--frames", "3", "--nr-scale", "2"), 0)
        first, second = self.calls()[:3], self.calls()[3:]
        self.assertEqual([r["size"] for r in first], ["96x64", "192x128", "192x128"])
        self.assertEqual([r["width"] for r in first], ["192", None, None])
        self.assertEqual(first[0]["cache"], second[0]["cache"])
        self.assertNotEqual(first[1]["cache"], second[1]["cache"])
        self.assertNotEqual(first[2]["cache"], second[2]["cache"])

    def test_pause_resume_and_retry_preserve_inputs(self):
        (self.root / "pause-once").touch()
        rows = self.layers[:3]
        self.assertEqual(self.run_layers(rows, "--frames", "3"), vp.PAUSED)
        self.assertFalse(list(self.work.glob("nr-layer-*")))
        (self.root / "pause").unlink()
        (self.root / "retry").touch()
        self.assertEqual(self.run_layers(rows, "--frames", "3"), 0)
        calls = self.calls()
        self.assertEqual([r["model"] for r in calls], [1, 1, 2, 2, 3])
        self.assertEqual(calls[2]["source"], calls[3]["source"])
        self.assertEqual(calls[3]["result"], calls[4]["source"])
        self.assertFalse(list(self.work.glob("nr-layer-*")))

    def test_reject_short_bytes_or_missing_evaluations(self):
        for mode in ("short", "wrong-count"):
            marker = self.root / mode
            marker.touch()
            with self.assertRaisesRegex(RuntimeError, "第 1 层"):
                self.run_layers(self.layers[:2], "--frames", "3")
            marker.unlink()
            self.assertFalse(list(self.work.glob("nr-layer-*")))
            self.assertFalse(self.out.exists())

    def test_budget_and_invalid_layers(self):
        with patch.object(vp, "STACK_CACHE_BUDGET", 32):
            self.assertEqual(self.run_layers(self.layers[:3], "--frames", "3", "--nr-stack-mode", "serial"), 0)
            self.assertTrue(all(row["dir"] is None for row in self.calls()))
        for invalid in ([{}] * 6, [{"render_scale": .25}], [{"edge_aware": 1}], [{}, {"preset": 9}]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.run_layers(invalid)
        with self.assertRaisesRegex(ValueError, "光流"):
            self.run_layers(self.layers[:1], "--nr-motion-vis")

    def test_cache_budget_shared_across_layers_and_space_checked_before_decode(self):
        rows = [{"preset": 1}, {"preset": 2}, {"preset": 3}]
        with patch.object(vp.shutil, "disk_usage", return_value=SimpleNamespace(total=1024**3, free=512*1024**2)):
            self.assertEqual(self.run_layers(rows, "--frames", "3"), vp.PAUSED)
            self.assertFalse((self.root / "calls").exists())
        # The mock writes 128 bytes of cache per layer. Allow only one more
        # full stage while fewer than 128 bytes have been committed.
        with patch.object(vp, "STACK_CACHE_BUDGET", vp.stack_cache_bytes((96, 64), 1, 3) + 64):
            self.assertEqual(self.run_layers(rows, "--frames", "3", "--nr-stack-mode", "serial"), 0)
        self.assertEqual([bool(row["dir"]) for row in self.calls()], [True, False, False])

    def test_vsr_runs_only_after_the_last_layer(self):
        vsr = self.root / "vsr.py"
        vsr.write_text("import sys\nraw=sys.stdin.buffer.read()\nsys.stdout.buffer.write(raw*4)\n")
        self.command(self.ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc2=s=384x360:r=8:d=1", "-c:v", "ffv1", self.source)
        with patch.object(vp.nvidia_video, "capabilities", return_value={"upscale": True, "interpolation": None}), \
                patch.object(vp.nvidia_video, "effect_files", return_value=[vsr]), \
                patch.object(vp, "vfx_command", return_value=[sys.executable, str(vsr)]) as upscale:
            self.assertEqual(self.run_layers(self.layers[:2], "--frames", "2", "--nr-scale", "2"), 0)
        upscale.assert_called_once()
        self.assertEqual(upscale.call_args.args[1:], ("vsr", "rgba64le", (384, 360), (768, 720)))
        self.assertEqual([c["size"] for c in self.calls()], ["384x360"]*2)
        self.assertEqual(self.checkpoint()["dimensions"], [768, 720])

    def test_empty_stack_does_not_change_legacy_stream(self):
        self.assertEqual(self.run_layers([], "--frames", "2", "--nr-preset", "3"), 0)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0]["depth"], 4)
        self.assertEqual(self.calls()[0]["model"], 3)
        self.assertNotIn("nr_layers", self.checkpoint())

    def test_cancel_worker_while_two_intermediate_files_are_live(self):
        (self.root / "hold").touch()
        group = ProcessGroup()
        try:
            worker = group.start([sys.executable, "-B", nr_video.__file__, "--in", str(self.source),
                "--out", str(self.out), "--exe", str(self.engine), "--codec", "ffv1",
                "--nvidia-profile", "rtx40", "--render-key", "render", "--nr-cache-key", "model",
                "--work-dir", str(self.work), "--nr-layers", json.dumps(self.layers[:3]), "--frames", "2"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            deadline = time.monotonic() + 12
            while not (self.root / "ready").exists():
                if worker.poll() is not None:
                    self.fail(worker.stderr.read().decode("utf-8", "replace"))
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.02)
            group.cancel()
            self.assertNotEqual(worker.wait(timeout=5), 0)
        finally:
            group.close()
        deadline = time.monotonic() + 3
        while list(self.work.glob("nr-layer-*")) and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertFalse(list(self.work.glob("nr-layer-*")))
        self.assertFalse(self.out.exists())

    def test_resident_one_invocation_and_exact_protocol(self):
        self.layers[0].update(style=2, intensity=1.2, local_structure=.6, local_tone=.7, global_tone=.8,
                              skin=.9, detail=1.1, color=.55, protect_skin=.35, protect_highlights=.4, stability=.65)
        with patch.object(vp.tempfile, "TemporaryFile", wraps=tempfile.TemporaryFile) as scratch:
            self.assertEqual(self.run_layers(self.layers, "--nr-stack-mode", "resident"), 0)
        self.assertFalse(any(call.kwargs.get("prefix") == "nr-layer-" for call in scratch.call_args_list))
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(len(call["passes"]) == 5 and not call["cache"] for call in calls))
        self.assertEqual(list(map(float, calls[0]["passes"][0])),
                         [1, 2, 1.2, .6, .7, .8, .9, 1.1, .55, .5, .35, .4, 1, .65])
        self.assertEqual([int(row[0]) for row in calls[1]["passes"]], [1, 2, 3, 2, 1])
        metrics = self.checkpoint()["metrics"]
        self.assertEqual((metrics["stack_mode"], metrics["stack_temp_bytes"]), ("resident", 0))
        self.assertEqual(metrics["initialization_ms"], 14)
        self.assertEqual(metrics["stack_processing_ms"], 20)
        self.assertEqual(metrics["stack_processed_frames"], 19)
        self.assertEqual(metrics["stack_processing_fps"], 950)
        self.assertEqual(metrics["timeline_source"], "ffprobe")
        self.assertLessEqual(metrics["timeline_scan_ms"], metrics["timeline_probe_ms"])
        self.assertEqual(metrics["engine_gpu_stage_ms"]["nr"], 4)
        self.assertEqual(metrics["nr_evaluated_frames"], 19 * 5)
        self.assertEqual([row["frames"] for row in metrics["nr_layers"]], [19] * 5)
        self.assertEqual([row["nr_width"] for row in metrics["nr_layers"]], [48, 72, 96, 72, 96])
        self.assertEqual([row["gpu_stage_ms"]["nr"] for row in metrics["nr_layers"]], [.8] * 5)
        self.assertEqual(self.run_layers(self.layers, "--nr-stack-mode", "resident"), 0)
        reused = self.checkpoint()["metrics"]
        self.assertEqual(reused["timeline_scan_ms"], 0)
        self.assertEqual(reused["timeline_source"], "checkpoint")
        self.assertEqual(reused["initialization_ms"], 0)
        self.assertNotIn("stack_processing_ms", reused)
        self.assertNotIn("stack_processing_fps", reused)

    def test_auto_uses_whole_job_and_keeps_tail_resident(self):
        # Each individual segment fits this synthetic budget. Together they exceed it.
        budget = sum(vp.stack_cache_bytes((96, 64), layer["render_scale"], 9) for layer in self.layers)
        with patch.object(vp, "STACK_CACHE_BUDGET", budget):
            self.assertEqual(self.run_layers(self.layers, "--frames", "10"), 0)
        self.assertEqual([len(call["passes"]) for call in self.calls()], [5, 5])
        self.assertEqual([call["frames"] for call in self.calls()], [9, 5])
        self.assertEqual(self.checkpoint()["metrics"]["stack_mode"], "resident")

    def test_auto_rechecks_serial_disk_and_preserves_the_decision_on_resume(self):
        (self.root / "unavailable").touch()
        rows = self.layers[:3]
        with patch.object(vp, "STACK_CACHE_BUDGET", 1):
            with patch.object(vp.shutil, "disk_usage", return_value=SimpleNamespace(
                    total=1024**3, free=512*1024**2 + 96*64*8*4)):
                self.assertEqual(self.run_layers(rows, "--frames", "3"), vp.PAUSED)
                self.assertFalse((self.root / "calls").exists())
            self.assertEqual(self.run_layers(rows, "--frames", "3"), 0)
            metrics = self.checkpoint()["metrics"]
            self.assertTrue(metrics["stack_fallback"])
            self.assertEqual(metrics["stack_mode"], "serial")
            self.assertEqual(metrics["stack_temp_bytes"], 96*64*8*3*2)
            (self.root / "unavailable").unlink()
            self.assertEqual(self.run_layers(rows, "--frames", "3"), 0)
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual(self.checkpoint()["metrics"]["stack_temp_bytes"], 0)

    def test_late_resource_exhaustion_pauses_without_mixing_modes(self):
        marker = self.root / "fail-second"
        marker.touch()
        with patch.object(vp, "STACK_CACHE_BUDGET", 1):
            self.assertEqual(self.run_layers(self.layers), vp.PAUSED)
        self.assertEqual(len(self.checkpoint()["segments"]), 1)
        marker.unlink()
        # Even if auto now favors serial, the first committed segment fixes the mode.
        self.assertEqual(self.run_layers(self.layers), 0)
        self.assertEqual([len(call["passes"]) for call in self.calls()], [5, 5])
        self.assertEqual(self.checkpoint()["metrics"]["reused_frames"], 7)
        self.assertEqual(self.checkpoint()["metrics"]["stack_processed_frames"], self.calls()[1]["frames"])
        self.assertEqual(self.checkpoint()["metrics"]["stack_processing_ms"], 10)

    def test_resident_fails_closed_on_wrong_layer_counts_and_explicit_failure(self):
        marker = self.root / "bad-layer"
        marker.touch()
        with self.assertRaisesRegex(RuntimeError, "第 5 层"):
            self.run_layers(self.layers, "--nr-stack-mode", "resident")
        marker.unlink()
        (self.root / "unavailable").touch()
        with self.assertRaisesRegex(RuntimeError, "NRSTACK_UNAVAILABLE"):
            self.run_layers(self.layers, "--nr-stack-mode", "resident")
        self.assertFalse(self.out.exists())

    def test_serial_restrictions_and_large_clip_limit(self):
        native = (96, 64)
        rows = [dict(row, detail=1) for row in self.layers]
        self.assertEqual(vp.choose_stack_mode(rows, native, (192, 128), [15], mode="resident"), "serial")
        self.assertEqual(vp.choose_stack_mode(rows, native, native, [15], mode="resident",
                                              protect_subtitles=True), "serial")
        rows[1]["detail"] = 0
        self.assertEqual(vp.choose_stack_mode(rows, native, native, [15], mode="resident"), "serial")
        with patch.object(vp, "SERIAL_RAW_TARGET", 1):
            self.assertEqual(self.run_layers(rows, "--segment-seconds", "10"), 0)
            self.assertEqual(self.checkpoint()["stack_segment_limit"], 8)
            self.assertEqual(len(self.checkpoint()["segments"]), 2)
            self.assertEqual(self.run_layers(rows, "--segment-seconds", "10", "--nr-stack-mode", "serial"), 0)
            self.assertEqual(len(self.checkpoint()["segments"]), 1)

    def test_resuming_a_short_serial_clip_keeps_its_segmentation_and_cache(self):
        self.assertEqual(self.run_layers(self.layers, "--segment-seconds", "10"), 0)
        self.assertEqual(len(self.checkpoint()["segments"]), 1)
        with patch.object(vp, "SERIAL_RAW_TARGET", 1), patch.object(vp, "STACK_CACHE_BUDGET", 1):
            self.assertEqual(self.run_layers(self.layers, "--segment-seconds", "10"), 0)
        self.assertEqual(len(self.calls()), 5)
        self.assertEqual(self.checkpoint()["metrics"]["stack_mode"], "serial")
        self.assertEqual(self.checkpoint()["metrics"]["reused_frames"], 15)
