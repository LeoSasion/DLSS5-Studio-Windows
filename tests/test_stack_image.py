"""Set STUDIO_TEST_IMAGE_ENGINE and STUDIO_TEST_RUNTIME_APP to opt into real GPU tests."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from studio_layers import Layer
from studio_stack_image import layer_args


class ImageLayerArguments(unittest.TestCase):
    def test_complete_ordered_chain(self):
        first = Layer(preset=1, style=2, intensity=.3, local_structure=.4, local_tone=.5,
                      global_tone=.6, skin=.7, detail=.8, color=.9, render_scale=.5,
                      protect_skin=.2, protect_highlights=.1, edge_aware=True)
        self.assertEqual(layer_args([]), [])
        self.assertEqual(layer_args([first]), [
            "--nr-image-layer", "1,2,0.3,0.4,0.5,0.6,0.7,0.8,0.9,0.5,0.2,0.1,1"])
        self.assertEqual(layer_args([first.model_copy(update={"stability": .99})]), layer_args([first]))
        for key, expected in (("light_guard", "0.5,0.0,0.0"),
                              ("denoise", "0.0,0.5,0.0"), ("edge_restore", "0.0,0.0,0.5")):
            active = first.model_copy(update={key: .5})
            self.assertEqual(layer_args([first, active])[3], layer_args([first])[1] + "," + expected)
        for count in range(1, 6):
            layers = [first] + [Layer(preset=3)] * (count - 1)
            args = layer_args(layers)
            self.assertEqual(args[::2], ["--nr-image-layer"] * count)
            self.assertEqual([int(row.split(",")[0]) for row in args[1::2]], [l.preset for l in layers])
        with self.assertRaises(ValueError):
            layer_args([first] * 6)


@unittest.skipUnless(os.getenv("STUDIO_TEST_IMAGE_ENGINE") and os.getenv("STUDIO_TEST_RUNTIME_APP"),
                     "requires a matching engine and installed NVIDIA runtime")
class ImageLayerGPU(unittest.TestCase):
    def setUp(self):
        from gpu_runtime import GpuRuntime
        from PIL import Image
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.input = self.root / "source.png"
        # A deterministic, textured fixture with a vertical alpha gradient.
        image = Image.new("RGBA", (960, 544))
        image.putdata([((x + y) % 256, (x ^ y) % 256, (x // 3 + y * 2) % 256, y % 256)
                       for y in range(544) for x in range(960)])
        image.save(self.input)
        self.gpu = GpuRuntime(os.environ["STUDIO_TEST_RUNTIME_APP"]).prepare()

    def render(self, name, layers, *extra):
        from PIL import Image
        out = self.root / name
        args = [os.environ["STUDIO_TEST_IMAGE_ENGINE"], "--nr-run", "--in", self.input,
                "--out", out, "--nr-cache-dir", out / "cache", *self.gpu.args(),
                *extra, *layer_args(layers)]
        proc = subprocess.run(args, cwd=Path(args[0]).resolve().parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding="utf-8", errors="replace", timeout=120,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        if "--nr-scale" in extra:
            self.assertNotIn("finishing the rest bilinear", proc.stdout,
                             "Use a complete staged engine with nvngx_dlss.dll for SR tests.\n" + proc.stdout)
        metrics = [json.loads(line[9:]) for line in proc.stdout.splitlines() if line.startswith("NRMETRIC ")]
        passes = [json.loads(line[8:]) for line in proc.stdout.splitlines() if line.startswith("NRLAYER ")]
        self.assertEqual(len(metrics), 1, proc.stdout)
        self.assertEqual(metrics[0]["nr_evaluated_frames"], len(layers) or 1)
        self.assertEqual([p["preset"] for p in passes], [l.preset for l in layers])
        count = len(layers) + int("--nr-scale" in extra) if "--nr-layer-previews" in extra else 1
        self.assertEqual(len(list(out.glob("*.png"))), count)
        self.assertEqual(len(list(out.rglob("*.nrstage"))), 0 if layers else 1)
        with Image.open(out / "source.png_nr.png") as image:
            for p, layer in zip(passes, layers):
                expected = [int(size * layer.render_scale + .5) for size in image.size]
                self.assertEqual([p["nr_width"], p["nr_height"]], expected)
            return image.copy()

    def test_layer_snapshots_preserve_feedback_and_alpha(self):
        from PIL import Image
        a = Layer(render_scale=.75, edge_aware=True, detail=.55, color=.4)
        b = Layer(preset=1, local_tone=0, protect_skin=.6, detail=.35)
        rows = [a, b, Layer(detail=.25)]
        captured = self.render("captured", rows, "--nr-layer-previews", "--nr-scale", "1.5")
        resized = self.render("resized", [Layer(detail=0)], "--nr-scale", "1.5")
        with Image.open(self.root / "captured/source.png_nr.layer-0.png") as base:
            self.assertEqual(base.tobytes(), resized.tobytes())
        for n in range(1, len(rows) + 1):
            independent = self.render(f"independent-{n}", rows[:n], "--nr-scale", "1.5")
            if n == len(rows):
                self.assertEqual(captured.tobytes(), independent.tobytes())
            else:
                with Image.open(self.root / "captured" / f"source.png_nr.layer-{n}.png") as snapshot:
                    self.assertEqual(snapshot.tobytes(), independent.tobytes())

    def test_still_filters_keep_protection_alpha_and_zero_blend(self):
        from PIL import Image
        filtered = Layer(light_guard=.7, denoise=.8, edge_restore=.6, detail=.65)
        plain = self.render("original", [Layer(detail=0)])
        skip = self.render("skip", [filtered.model_copy(update={"detail": 0})])
        self.assertEqual(plain.tobytes(), skip.tobytes())
        mixed = self.render("mixed", [filtered, filtered], "--nr-layer-previews",
                            "--nr-protect", "0,0,0.5,1")
        self.assertEqual(plain.getchannel("A").tobytes(), mixed.getchannel("A").tobytes())
        box = (0, 0, plain.width // 2, plain.height)
        self.assertEqual(plain.crop(box).tobytes(), mixed.crop(box).tobytes())
        self.assertNotEqual(mixed.tobytes(), plain.tobytes())
        first = self.render("filtered", [filtered], "--nr-protect", "0,0,0.5,1")
        with Image.open(self.root / "mixed/source.png_nr.layer-1.png") as stage:
            self.assertEqual(first.tobytes(), stage.tobytes())

    def test_real_feedback_and_one_time_upscale(self):
        a = Layer(preset=1, style=1, local_tone=.5)
        b = Layer(preset=2, style=2, intensity=.8, render_scale=.75, edge_aware=True)
        passthrough = Layer(detail=0, render_scale=.5)
        legacy = self.render("legacy", [], "--nr-preset", "1", "--nr-style", "1",
                             "--nr-local-tone", ".5", "--nr-global-tone", "1", "--nr-skin", "1")
        one = self.render("one", [a], "--nr-detail", "0")
        self.assertEqual(one.tobytes(), legacy.tobytes())
        self.assertEqual(self.render("two", [a, passthrough]).tobytes(), one.tobytes())
        ab = self.render("ab", [a, b])
        ba = self.render("ba", [b, a])
        self.assertNotEqual(ab.tobytes(), ba.tobytes())
        for count in (3, 4, 5):
            stack = [a, b] + [passthrough] * (count - 2)
            self.assertEqual(self.render(str(count), stack).tobytes(), ab.tobytes())
        upscaled = self.render("upscaled", [a, b, a, b, a], "--nr-scale", "1.5")
        self.assertEqual(upscaled.size, (1440, 816))
