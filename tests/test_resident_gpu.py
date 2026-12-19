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
            self.assertEqual(replay["cached_nr_frames"], frames)
            self.assertEqual(replay["nr_evaluated_frames"], 0)
            self.assertTrue(initial == cached, "cache replay changed packed output")
            _, changed = render("auto")
            self.assertEqual(changed["nr_evaluated_frames"], frames)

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

        def render(inp, rows, transfer):
            args = [engine, "--nr-video", "--nr-in", f"{width}x{height}", "--nr-fps", "24",
                    "--nr-pixel-format", "rgba64le", "--nr-transfer", transfer, "--nr-ui-correction", "0",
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
            self.assertEqual(data["nr_evaluated_frames"], frames * len(rows))
            return result.stdout, data

        for transfer in ("pq", "hlg", "sdr"):
            with self.subTest(transfer=transfer):
                reference = source
                resets = []
                for layer in layers:
                    reference, stats = render(reference, [layer], transfer)
                    resets.append(stats["reset_count"])
                actual, stats = render(source, layers, transfer)
                self.assertEqual(stats["stack_mode"], "resident")
                self.assertEqual(stats["stack_temp_bytes"], 0)
                self.assertEqual([p["reset_count"] for p in stats["nr_layers"]], resets)
                self.assertTrue(reference == actual, "resident feedback changed RGBA16 pixels")
