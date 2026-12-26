"""Optional real-device regression. The serial chain is the pixel reference."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from studio_layers import recipes
from video_pipeline import resident_args


@unittest.skipUnless(os.getenv("STUDIO_TEST_VIDEO_ENGINE") and os.getenv("STUDIO_TEST_RUNTIME_APP"),
                     "requires the matching Windows engine, GPU and runtime")
class ResidentPixels(unittest.TestCase):
    def test_packed_rgba_replay_and_motion_selection(self):
        from gpu_runtime import GpuRuntime
        engine = Path(os.environ["STUDIO_TEST_VIDEO_ENGINE"]).resolve()
        gpu = GpuRuntime(os.environ["STUDIO_TEST_RUNTIME_APP"]).prepare()
        # The width exercises row padding in both the upload and readback paths.
        width, height, frames = 1442, 810, 6
        source = np.random.default_rng(42).integers(0, 256, (frames, height, width, 4), np.uint8)
        with tempfile.TemporaryDirectory() as cache:
            def render(mode):
                args = [engine, "--nr-video", "--nr-in", f"{width}x{height}", "--nr-pixel-format", "rgba",
                        "--nr-cache-dir", cache, "--nr-cache-frames", str(frames), "--nr-motion-engine", mode,
                        "--nr-fps", "24", "--nr-stability", "0", "--nr-cache-key", "packed-replay", *gpu.args()]
                proc = subprocess.run(args, cwd=engine.parent, input=source.tobytes(), capture_output=True,
                                      creationflags=subprocess.CREATE_NO_WINDOW, timeout=90)
                logs = proc.stderr.decode("utf8", "replace")
                self.assertEqual(proc.returncode, 0, logs)
                metrics = next(json.loads(line[9:]) for line in logs.splitlines() if line.startswith("NRMETRIC "))
                self.assertEqual(len(proc.stdout), source.nbytes)
                return proc.stdout, metrics

            initial, first = render("nvof-fast")
            cached, replay = render("nvof-fast")
            self.assertEqual(first["nr_evaluated_frames"], frames)
            self.assertEqual(first["direct_readback_frames"], 0)
            self.assertEqual(replay["cached_nr_frames"], frames)
            self.assertEqual(replay["nr_evaluated_frames"], 0)
            self.assertTrue(initial == cached, "cache replay changed packed output")
            _, changed = render("auto")
            self.assertEqual(changed["nr_evaluated_frames"], frames)

    def test_packed_pipeline_stops_on_broken_frame_or_output(self):
        from gpu_runtime import GpuRuntime
        engine = Path(os.environ["STUDIO_TEST_VIDEO_ENGINE"]).resolve()
        gpu = GpuRuntime(os.environ["STUDIO_TEST_RUNTIME_APP"]).prepare()
        args = [engine, "--nr-video", "--nr-in", "1280x720", "--nr-pixel-format", "rgba64le",
                "--nr-fps", "24", *gpu.args()]
        flags = dict(cwd=engine.parent, creationflags=subprocess.CREATE_NO_WINDOW)
        source = bytes(1280 * 720 * 8 * 6)
        partial = subprocess.run(args, input=source[:-1], capture_output=True, timeout=60, **flags)
        self.assertNotEqual(partial.returncode, 0)
        self.assertIn(b"truncated raw video frame", partial.stderr)
        layers = next(r["layers"] for r in recipes() if r["id"] == "scales")
        for extra in ([], resident_args(layers)):
            with self.subTest(resident=bool(extra)), tempfile.TemporaryFile() as frames:
                frames.write(source)
                frames.seek(0)
                with subprocess.Popen(args + extra, stdin=frames, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, **flags) as child:
                    child.stdout.close()
                    try:
                        self.assertNotEqual(child.wait(timeout=60), 0)
                    finally:
                        if child.poll() is None:
                            child.kill()

    def test_separate_model_parameters_history_and_color(self):
        from gpu_runtime import GpuRuntime
        engine = Path(os.environ["STUDIO_TEST_VIDEO_ENGINE"]).resolve()
        gpu = GpuRuntime(os.environ["STUDIO_TEST_RUNTIME_APP"]).prepare()
        # Deliberately alternate model, scale, fusion and protection. A shared
        # NGX parameter block can pass tests that use identical layers.
        layers = next(r["layers"] for r in recipes() if r["id"] == "scales")
        width, height, frames = 1280, 720, 5
        rng = np.random.default_rng(14)
        pattern = rng.integers(0, 65536, (height, width, 4), np.uint16)
        # Exercise alpha, nonzero low bits, motion, a hard cut and history.
        source = b"".join(np.roll(pattern if i < 3 else pattern // 12, i*3, axis=1).tobytes()
                          for i in range(frames))

        def render(inp, rows, transfer, mode):
            args = [engine, "--nr-video", "--nr-in", f"{width}x{height}", "--nr-fps", "24",
                    "--nr-pixel-format", "rgba64le", "--nr-transfer", transfer, "--nr-ui-correction", "0",
                    "--nr-motion", "1", "--nr-motion-engine", mode,
                    "--nr-primaries", "bt709" if transfer == "sdr" else "bt2020", *gpu.args()]
            for k, v in rows[0].items():
                args.extend(("--nr-" + k.replace("_", "-"), str(int(v) if isinstance(v, bool) else v)))
            if len(rows) > 1:
                args.extend(resident_args(rows))
            result = subprocess.run(args, cwd=engine.parent, input=inp, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=120, creationflags=subprocess.CREATE_NO_WINDOW)
            logs = result.stderr.decode("utf8", "replace")
            self.assertEqual(result.returncode, 0, logs)
            data = next(json.loads(s[9:]) for s in logs.splitlines() if s.startswith("NRMETRIC "))
            self.assertEqual(len(result.stdout), len(inp))
            self.assertEqual(data["nr_evaluated_frames"], len(inp) // pattern.nbytes * len(rows))
            self.assertGreaterEqual(data["stage_ms"]["input_wait"], 0)
            self.assertGreaterEqual(data["stage_ms"]["output_wait"], 0)
            if len(rows) == 1:
                self.assertIn(data["motion_backend"], ("nvof", "lk") if mode == "auto" else (mode,))
                if rows[0]["detail"] and not rows[0].get("protect_subtitles"):
                    self.assertEqual(data["direct_readback_frames"], len(inp) // pattern.nbytes)
                    self.assertGreater(data["gpu_stage_ms"]["motion_compute"], 0)
            return result.stdout, data

        for transfer, mode in (("pq", "auto"), ("hlg", "auto"), ("sdr", "auto"), ("pq", "lk")):
            with self.subTest(transfer=transfer, mode=mode):
                reference = source
                resets = []
                for layer in layers:
                    reference, stats = render(reference, [layer], transfer, mode)
                    resets.append(stats["reset_count"])
                actual, stats = render(source, layers, transfer, mode)
                self.assertEqual(stats["stack_mode"], "resident")
                self.assertEqual(stats["stack_temp_bytes"], 0)
                self.assertEqual(stats["direct_readback_frames"], frames)
                self.assertEqual(stats["stack_fence_waits"], frames * (len(layers) + 1))
                self.assertGreater(stats["gpu_stage_ms"]["motion_compute"], 0)
                if mode == "lk":
                    self.assertTrue(all(row["motion_backend"] == "lk" for row in stats["nr_layers"]))
                self.assertEqual([p["reset_count"] for p in stats["nr_layers"]], resets)
                self.assertTrue(reference == actual, "resident feedback changed RGBA16 pixels")
                # EOF can arrive before the first frame reaches the final layer.
                short = source[:2 * pattern.nbytes]
                prefix, _ = render(short, layers, transfer, mode)
                self.assertTrue(prefix == reference[:len(short)], "lost or reordered frames at EOF")
