import sys
import unittest
from pathlib import Path
from typing import get_args
from pydantic import ValidationError
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from studio_server import Settings, OutputSize, engine, model_args
import studio_cache
import nr_video

class SettingsTests(unittest.TestCase):
    def test_obsolete_resize_inputs_rejected(self):
        for fields in ({'width':640}, {'height':480}, {'scale':2}, {'size':'×2'}, {'size':'自定义'}, {'size':'8K (7680×4320)'}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                Settings(asset_id='test', **fields)

    def test_guided_and_caption_controls_recompose_without_repeating_inference(self):
        s = Settings(asset_id='test', render_scale=.5)
        item = dict(kind="video", path=__file__, duration=10)
        guided = s.model_copy(update=dict(edge_aware=True))
        captions = s.model_copy(update=dict(protect_subtitles=True))
        for changed in (guided, captions):
            self.assertNotEqual(studio_cache.render_keys(s, item, {}), studio_cache.render_keys(changed, item, {}))
            self.assertEqual(studio_cache.model_stage_key(s, item, {}), studio_cache.model_stage_key(changed, item, {}))
        image = dict(kind="image", path=__file__)
        before = studio_cache.render_keys(s, image, {})
        after = studio_cache.render_keys(guided, image, {})
        self.assertNotEqual(before[0], after[0])
        self.assertEqual(before[1], after[1])
        self.assertEqual(before, studio_cache.render_keys(captions, image, {}))
        both = guided.model_copy(update=dict(protect_subtitles=True))
        self.assertNotIn("--nr-protect-subtitles", model_args(both))
        self.assertNotIn("--nr-edge-aware", model_args(both.model_copy(update=dict(render_scale=1))))
        args = nr_video.build_parser().parse_args(["--in","a","--out","b",*model_args(both, for_video=True)])
        self.assertEqual((args.nr_edge_aware, args.nr_protect_subtitles), (1, 1))

    def test_defaults_and_named_sizes(self):
        settings = Settings(asset_id='test')
        self.assertEqual(settings.skin, 1)
        self.assertEqual(settings.global_tone, 1)
        self.assertEqual(settings.size, '原始尺寸（不放大）')
        self.assertEqual(len(get_args(OutputSize)), 5)
        for size in get_args(OutputSize):
            self.assertEqual(Settings(asset_id='test', size=size).size, size)

    def test_portrait_and_non_widescreen_preserve_proportions(self):
        for source, expected in (((1920,1080),(3840,2160)), ((2160,3840),(2160,3840)), ((1448,1086),(2880,2160)), ((1000,1000),(2160,2160))):
            with self.subTest(source=source):
                self.assertEqual(engine.fit_box(*source, '3840x2160'), expected)

if __name__ == '__main__':
    unittest.main()
