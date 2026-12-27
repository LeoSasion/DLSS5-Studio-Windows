"""API and cache contracts for actual, ordered NR passes."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import Mock, patch

from pydantic import ValidationError
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import studio_server as server
import studio_cache as cache
from studio_layers import Layer, parse_layers, recipes


class ChainContract(unittest.TestCase):
    item = {"kind": "video", "path": __file__, "width": 1280, "height": 720, "duration": 10}

    def settings(self, rows=(), **opts):
        return server.Settings(asset_id="sample", layers=list(rows), **opts)

    def test_library_is_editable_and_roundtrips(self):
        with patch.object(server.GPU, "public", return_value={}):
            library = server.options()["layer_recipes"]
        self.assertEqual(len(library), len({r["id"] for r in library}))
        self.assertEqual(set(range(1, 6)), {len(r["layers"]) for r in library})
        for row in library:
            self.assertTrue(row["url"].startswith("https://"))
            settings = self.settings(row["layers"])
            server.validate_settings(settings)
            self.assertEqual(settings.model_dump()["layers"], row["layers"])
            self.assertEqual(parse_layers(json.dumps(row["layers"])), row["layers"])
        library[0]["layers"][0]["skin"] = .071
        self.assertNotEqual(library, recipes())

    def test_invalid_settings_and_motion(self):
        for rows in ([{}]*6, [{"preset": 0}], [{"style": 4}], [{"color": 1.1}],
                     [{"render_scale": .49}], [{"skin": True}], [{"intensity": float("nan")}],
                     [{"edge_aware": "no"}], [{"out": "x"}]):
            with self.assertRaises(ValidationError):
                self.settings(rows)
        with self.assertRaises(HTTPException):
            server.validate_settings(self.settings([{}], motion_vis=True))
        self.assertEqual(json.dumps(Layer().model_dump()), json.dumps(Layer(**Layer().model_dump()).model_dump()))

    def test_image_library_does_not_change_community_or_video_defaults(self):
        with patch.object(server.GPU, "public", return_value={}):
            options = server.options()
            library = options["image_recipes"]
            ids = {r["id"] for r in library}
            self.assertEqual(len(ids), len(library))
            self.assertFalse({r["id"] for r in options["layer_recipes"]} & ids)
            self.assertTrue({"portrait", "cel", "landscape", "scenery"} <= ids)
            for item in library:
                s = self.settings(item["layers"])
                server.validate_settings(s)
                self.assertEqual(s.model_dump()["layers"], item["layers"])
                self.assertFalse(s.layer_previews)
                self.assertTrue(all(layer.stability == 0 for layer in s.layers))
                if item.get("category") == "community":
                    self.assertTrue(all(layer.detail == 1 for layer in s.layers))
                elif item["id"] == "shade5":
                    self.assertEqual([layer.detail for layer in s.layers], [.05, .1, .2, .6, .95])
                else:
                    self.assertGreaterEqual(len(s.layers), 1 if item["id"] in ("jpeg", "grain") else 2)
                    self.assertTrue(all(a.detail > b.detail for a, b in zip(s.layers, s.layers[1:])))
            library[0]["layers"][0]["detail"] = 0
            self.assertNotEqual(library, server.options()["image_recipes"])

    def test_character_presets_target_sdr_and_can_be_edited_independently(self):
        with patch.object(server.GPU, "public", return_value={}):
            library = server.options()["image_recipes"]
        entries = {r["id"]: r["layers"] for r in library if r.get("category") == "character"}
        self.assertEqual(set(entries), {"real3d", "compressed3d", "cinematic", "softphoto", "grain", "jpeg", "noisy",
                                        "deepnoise", "acface", "portrait5", "shade5"})
        self.assertEqual(entries["grain"], [{**entries["jpeg"][0], "denoise": .6}])
        self.assertEqual(entries["jpeg"][0]["denoise"], .85)
        self.assertEqual(entries["noisy"][0], {**entries["jpeg"][0], "denoise": 1})
        self.assertEqual([row["denoise"] for row in entries["noisy"]], [1, .55])
        self.assertEqual([row["denoise"] for row in entries["deepnoise"]], [1, 1, 1])
        self.assertEqual(entries["deepnoise"][0], entries["noisy"][0])
        self.assertIsNot(entries["noisy"][0], entries["jpeg"][0])
        image = dict(self.item, kind="image")
        for name, layers in entries.items():
            settings = self.settings(layers)
            server.validate_media(settings, image)
            self.assertEqual(parse_layers(json.dumps(layers)), layers)
            self.assertTrue({"light_guard", "denoise", "edge_restore"}.isdisjoint(settings.model_dump()))
            self.assertEqual(server.Settings.model_validate(settings.model_dump()), settings)
            if name not in ("compressed3d", "grain", "jpeg", "noisy", "deepnoise"):
                self.assertTrue(all(layer.denoise == 0 for layer in settings.layers))
            if name == "real3d":
                self.assertEqual([layer.render_scale for layer in settings.layers], [.75, 1])

    def test_sdr_community_controls_are_explicit_and_derived_recipes_keep_separate_values(self):
        from studio_layers import image_recipes
        rows = {r["id"]: r for r in image_recipes()}
        self.assertEqual({k for k, r in rows.items() if r.get("auto_mask")},
                         {"acface", "portrait5", "shade5", "cinema70", "dualstyle"})
        self.assertFalse(self.settings().auto_mask)
        self.assertFalse(any("auto_mask" in r for r in recipes()))
        for key in ("acface", "portrait5", "shade5", "cinema70", "dualstyle", "real3d", "cinematic"):
            self.assertTrue(rows[key]["url"].startswith("https://www.reddit.com/r/DLSS/"))
        for k in ("dualstyle", "cinematic"):
            self.assertEqual([(r["style"], r["intensity"], r["local_structure"]) for r in rows[k]["layers"]],
                             [(1, .8, .85), (2, .7, .55)])
        self.assertEqual([r["local_tone"] for r in rows["dualstyle"]["layers"]], [.8, .6])
        self.assertEqual([r["local_tone"] for r in rows["cinematic"]["layers"]], [.15, 0])
        self.assertEqual([r["preset"] for r in rows["portrait5"]["layers"]], [1, 3, 1, 3, 3])
        self.assertEqual([r["detail"] for r in rows["portrait5"]["layers"]], [.65, .35, .2, .1, .05])
        for i, (orig, late) in enumerate(zip(rows["portrait5"]["layers"], rows["shade5"]["layers"], strict=True)):
            self.assertEqual(late, {**orig, "detail": [.05, .1, .2, .6, .95][i],
                                    "color": .8 if i >= 3 else orig["color"]})
        self.assertEqual([r["skin"] for r in rows["acface"]["layers"]], [0, 0])
        rows["portrait5"]["layers"][0]["skin"] = 1
        self.assertEqual(rows["acface"]["layers"][0]["skin"], 0)
        self.assertEqual(rows["shade5"]["layers"][0]["skin"], .2)

    def test_still_filters_are_opt_in_part_of_exact_result_only(self):
        image = dict(self.item, kind="image")
        key = lambda rows: cache.render_keys(self.settings(rows), image, {})[0]
        for name in ("light_guard", "denoise", "edge_restore"):
            self.assertNotIn(name, Layer(**{name: 0}).model_dump())
            self.assertEqual(key([{}, {}]), key([{}, {name: 0}]))
            self.assertNotEqual(key([{}, {}]), key([{}, {name: .5}]))
            self.assertNotEqual(key([{}, {name: .5}]), key([{name: .5}, {}]))
            for value in (-.01, 1.01, float("nan")):
                with self.assertRaises(ValidationError):
                    self.settings([{name: value}])
            rows = [{}, {name: .75}]
            server.validate_media(self.settings(rows), image)
            for args, media in (({}, self.item), ({"hdr": True}, image)):
                with self.assertRaises(HTTPException) as e:
                    server.validate_media(self.settings(rows, **args), media)
                self.assertEqual(e.exception.status_code, 400)

    def test_layer_previews_require_explicit_still_render(self):
        image = dict(self.item, kind="image")
        for rows in [[], [{}]]:
            with self.assertRaises(HTTPException):
                server.validate_settings(self.settings(rows, layer_previews=True))
        with self.assertRaises(HTTPException):
            server.validate_settings(self.settings([{}, {}], layer_previews=True, job_kind="frame"))
        s = self.settings([{}, {}], layer_previews=True)
        server.validate_settings(s)
        server.validate_media(s, image)
        with self.assertRaises(HTTPException):
            server.validate_media(s, self.item)
        plain = self.settings([{}, {}])
        with patch.object(server.engine, "size_args_image", return_value=[]):
            render = lambda settings: server.build_command(settings, image, Path("."), Mock(args=lambda: []))
            self.assertNotIn("--nr-layer-previews", render(plain))
            self.assertEqual(render(s), render(plain) + ["--nr-layer-previews"])
        self.assertNotEqual(cache.render_keys(plain, image, {})[0], cache.render_keys(s, image, {})[0])
        legacy = plain.model_dump(exclude={"layer_previews"})
        for item in (image, self.item):
            self.assertEqual(cache.render_keys(plain, item, {}), cache.render_keys(legacy, item, {}))

    def test_preview_clone_and_integrity_are_owned_by_the_new_job(self):
        with TemporaryDirectory() as tmp, patch.object(server, "OUTPUTS", Path(tmp)), patch.dict(server.jobs, clear=True):
            result = Path(tmp, "original", "photo.png_nr.png")
            result.parent.mkdir()
            result.write_bytes(b"final")
            shot = cache.layer_preview(result, 1)
            shot.write_bytes(b"first")
            original = dict(status="done", result_path=str(result), preview_path=str(result),
                            settings=self.settings([{}, {}], layer_previews=True).model_dump(),
                            layer_sha256={"1": cache.digest_file(shot)})
            self.assertTrue(cache.valid_result(original))
            clone = dict(original, **cache.clone_result(original, Path(tmp, "copy")))
            server.jobs["copy"] = dict(clone, id="copy")
            info = server.public_job(server.jobs["copy"])
            self.assertEqual(info["layer_previews"], ["/api/jobs/copy/layers/1"])
            self.assertNotIn("resized_preview", info)
            self.assertNotIn("layer_sha256", info)
            shot.unlink()
            self.assertFalse(cache.valid_result(original))
            self.assertTrue(cache.valid_result(clone))
            other = cache.layer_preview(clone["result_path"], 1)
            self.assertEqual(Path(server.layer_image("copy", 1).path), other)
            for n in (0, 2, 5, -1):
                with self.assertRaises(HTTPException):
                    server.layer_image("copy", n)
            base = cache.layer_preview(clone["result_path"], 0)
            base.write_bytes(b"upscaled")
            clone["layer_sha256"]["0"] = cache.digest_file(base)
            self.assertTrue(cache.valid_result(clone))
            self.assertEqual(server.public_job(server.jobs["copy"])["resized_preview"], "/api/jobs/copy/layers/0")
            self.assertEqual(Path(server.layer_image("copy", 0).path), base)
            base.unlink()
            self.assertFalse(cache.valid_result(clone))
            del clone["layer_sha256"]["0"]
            other.write_bytes(b"bad")
            self.assertFalse(cache.valid_result(clone))
            other.unlink()
            with self.assertRaises(HTTPException):
                server.layer_image("copy", 1)

    def test_discard_only_unfinished_job_snapshots(self):
        with TemporaryDirectory() as tmp, patch.object(server, "OUTPUTS", Path(tmp)):
            folder = Path(tmp, "image")
            folder.mkdir()
            keep = ["source.png_nr.png", "source.png_nr.layer-10.png", "personal.png"]
            for name in keep + ["source.png_nr.layer-0.png", "source.png_nr.layer-4.png"]:
                (folder / name).write_bytes(b"fixture")
            server.discard_layer_previews("image")
            self.assertCountEqual([f.name for f in folder.iterdir()], keep)

    def test_build_both_commands(self):
        selection = Mock(args=lambda: [], profile=None, nr_preset=2)
        for count in range(6):
            s = self.settings([{"preset": i%3+1, "style": 2} for i in range(count)])
            if count:
                self.assertEqual((s.preset, s.style), ("预设 1", "电影"))
            v = server.build_command(s, self.item, Path("."), selection)
            self.assertEqual("--nr-layers" in v, bool(count))
            if count:
                self.assertEqual(parse_layers(v[v.index("--nr-layers")+1]), s.model_dump()["layers"])
            with patch.object(server.engine, "size_args_image", return_value=[]):
                p = server.build_command(s, dict(self.item, kind="image"), Path("."), selection)
            self.assertEqual("--nr-cache-dir" in p, not count)
            self.assertEqual(p.count("--nr-image-layer"), count)

    def test_key_covers_upstream_and_preserves_single(self):
        a, b = {"preset": 1}, {"preset": 2}
        view = lambda rows, **v: cache.model_stage_key(self.settings(rows, **v), self.item, {})
        key = view([a, b])
        self.assertEqual(key, view([a, dict(b, detail=.2, color=.55, stability=.6)]))
        for rows in ([a], [a, b, b], [b, a], [dict(a, detail=.2), b], [a, dict(b, local_tone=.2)]):
            self.assertNotEqual(key, view(rows))
        self.assertNotEqual(key, view([a, b], protect_subtitles=True))
        self.assertNotEqual(key, view([a, b], protect_region=[0, 0, .2, .2]))
        self.assertNotIn("layers", cache.canonical_settings(self.settings(), self.item))
        image = dict(self.item, kind="image")
        for item in (self.item, image):
            exact = lambda rows: cache.render_keys(self.settings(rows), item, {})[0]
            self.assertNotEqual(exact([a, b]), exact([a, dict(b, detail=.2)]))
            self.assertEqual(exact([a, b]) == exact([a, dict(b, stability=.5)]), item is image)

    def test_image_lookup_restricts_stage_reuse(self):
        with patch.dict(server.assets, sample=dict(self.item, kind="image")), \
             patch.object(server.GPU, "prepare"), patch.object(server, "runtime_identity", return_value={}), \
             patch.object(server, "image_stage_match", return_value=None) as stage:
            result = server.cache_lookup(self.settings([{}, {}]))
            stage.assert_not_called()
            self.assertFalse(result["stage_reusable"])

    def test_single_frame_cannot_certify_continuous_video(self):
        metrics = dict(frames=1, nr_evaluated_frames=5, nr_layers=[{"nr_evaluated_frames": 1}]*5)
        self.assertFalse(server.continuous_nr(metrics))
        metrics["frames"] = 10
        self.assertFalse(server.continuous_nr(metrics))
        metrics["nr_layers"][0] = {"nr_evaluated_frames": 10}
        self.assertTrue(server.continuous_nr(metrics))
