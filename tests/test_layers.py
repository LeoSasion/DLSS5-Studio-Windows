"""API and cache contracts for actual, ordered NR passes."""
import json
from pathlib import Path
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
