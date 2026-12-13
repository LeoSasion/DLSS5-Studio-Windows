"""Resource estimates exercise the real route chooser without a GPU or decoder."""
from copy import deepcopy
import math
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import studio_vram
import video_pipeline


def layer(scale=1, stability=.4, detail=1):
    return NS(render_scale=scale, stability=stability, detail=detail)


class StackBudget(unittest.TestCase):
    def setUp(self):
        self.item = dict(kind='video', width=1920, height=1080, frame_count=900, fps=30)
        self.settings = NS(size='原始尺寸（不放大）', job_kind='full', motion_vis=False, motion=True,
                           codec='hevc_nvenc', bit_depth=10, frame_interpolation=False, clip_duration=3,
                           clip_start=0, segment_seconds=10, warmup_frames=16, frames=0,
                           protect_subtitles=False, layers=[layer(), layer(.75), layer(.5)])
        self.gpu = NS(selection=NS(name='Fixture', adapter=1, luid='selected', profile='rtx40'),
                      enumerate_fn=lambda: [dict(index=1, luid='selected', vram_mb=1600)])

    def budget(self):
        return studio_vram.estimate(self.item, self.settings, self.gpu)

    def test_full_stack_keeps_per_layer_resources_and_saves_only_serial_peak(self):
        original = deepcopy(self.settings)
        v = self.budget()
        s = v['stack']
        self.assertEqual(s['mode'], 'resident')
        self.assertEqual(v['estimated_mb'], s['resident_mb'])
        # The native memory guard includes a per-layer allocation even at low scales.
        grid = 1920 * 1080 / 1024**2
        native = 512 + 56 * grid + sum(220 + grid * (16 + row.render_scale**2 * 200)
                                      for row in self.settings.layers)
        self.assertGreaterEqual(s['resident_mb'], native)
        self.assertLess(s['resident_mb'], native + len(v['stages']))
        self.assertGreater(s['resident_mb'], s['serial_mb'])
        self.assertTrue(v['warning'])
        self.assertEqual(s['segment_frames'], 324)
        self.assertEqual((s['cache_mb'], s['raw_mb']), (0, 0))
        self.assertIn('层间合成缓冲', [part['name'] for part in v['stages']])
        self.assertEqual(original, self.settings)
        self.settings.protect_subtitles = True
        serial = self.budget()
        self.assertEqual(serial['stack']['mode'], 'serial')
        self.assertEqual(serial['estimated_mb'], s['serial_mb'])
        self.assertFalse(serial['warning'])
        self.assertEqual(serial['stack']['raw_mb'], s['saved_raw_mb'])
        self.assertLessEqual(serial['stack']['raw_mb'], 2 * video_pipeline.SERIAL_RAW_TARGET / 1024**2)
        self.assertEqual(serial['stack']['segment_frames'],
                         video_pipeline.serial_segment_cap((1920, 1080), 30, 16, 8) + 24)

    def test_clip_and_frame_limits_include_pre_roll_and_bound_model_cache(self):
        self.settings.job_kind = 'clip'
        self.settings.clip_start = 2
        self.settings.clip_duration = .4
        self.settings.layers = [layer(.5), layer(.5)]
        s = self.budget()['stack']
        self.assertEqual((s['segment_frames'], s['mode']), (28, 'serial'))
        self.assertEqual(s['raw_mb'], math.ceil(1920 * 1080 * 8 * 28 / 1024**2))
        self.assertEqual(s['cache_mb'], math.ceil(2 * video_pipeline.stack_cache_bytes(
            (1920, 1080), .5, 28) / 1024**2))
        self.settings.frames = 3
        self.assertEqual(self.budget()['stack']['segment_frames'], 19)

    def test_streaming_budget_omits_model_cache_but_keeps_serial_scratch(self):
        self.settings.job_kind = 'clip'
        self.settings.clip_duration = .4
        self.settings.layers = [layer(.5), layer(.5)]
        self.settings.checkpoint_mode = 'stream'
        stream = self.budget()['stack']
        self.assertEqual((stream['checkpoint_mode'], stream['cache_mb']), ('stream', 0))
        self.settings.checkpoint_mode = 'auto'
        small = self.budget()['stack']
        self.assertEqual(small['checkpoint_mode'], 'lossless')
        self.assertGreater(small['cache_mb'], 0)
        self.assertEqual(small['raw_mb'], stream['raw_mb'])
        self.settings.job_kind = 'full'
        self.assertEqual(self.budget()['stack']['checkpoint_mode'], 'append')
        self.settings.container = 'mkv'
        self.assertEqual(self.budget()['stack']['checkpoint_mode'], 'stream')
        self.settings.frame_interpolation = True
        self.assertEqual(self.budget()['stack']['checkpoint_mode'], 'lossless')

    def test_auto_uses_entire_job_even_if_each_segment_fits(self):
        self.item.update(width=640, height=360, fps=24, frame_count=360)
        self.settings.layers = [layer(), layer()]
        self.settings.frames = 240
        self.assertEqual(self.budget()['stack']['mode'], 'serial')
        self.settings.frames = 0
        self.assertEqual(self.budget()['stack']['mode'], 'resident')
        self.settings.layers[1].detail = 0
        s = self.budget()['stack']
        self.assertEqual(s['mode'], 'serial')
        self.assertLessEqual(s['cache_mb'], 1024)

    def test_long_footage_groups_middle_segments_without_skipping_the_tail(self):
        self.item.update(frame_count=10**10)
        groups = list(studio_vram._segment_groups(self.item, self.settings))
        self.assertLessEqual(len(groups), 4)
        self.assertEqual(sum(repeat for _, repeat in groups), math.ceil(10**10 / 300))
        self.assertEqual(groups[-1], (116, 1))
        self.assertEqual(self.budget()['stack']['segment_frames'], 324)
        self.settings.protect_subtitles = True
        self.assertEqual(self.budget()['stack']['mode'], 'serial')

    def test_external_upscaling_can_keep_native_grid_but_internal_cannot(self):
        self.settings.size = '4K (3840×2160)'
        with patch.object(studio_vram.nvidia_video, 'capabilities', return_value={'upscale': True}):
            self.assertEqual(self.budget()['stack']['mode'], 'resident')
            self.item['transfer'] = 'smpte2084'
            self.assertEqual(self.budget()['stack']['mode'], 'serial')
        self.item['transfer'] = 'sdr'
        with patch.object(studio_vram.nvidia_video, 'capabilities', return_value={'upscale': False}):
            self.assertEqual(self.budget()['stack']['mode'], 'serial')

    def test_smaller_grids_and_stability_affect_resident_estimate(self):
        v = self.budget()
        self.settings.layers[1].render_scale = .5
        smaller = self.budget()['estimated_mb']
        self.assertLess(smaller, v['estimated_mb'])
        self.settings.layers[1].stability = 0
        self.assertLess(self.budget()['estimated_mb'], smaller)

    def test_single_pass_frames_and_images_have_no_video_stack_storage(self):
        self.settings.job_kind = 'frame'
        self.assertNotIn('stack', self.budget())
        self.settings.job_kind = 'full'
        self.item['kind'] = 'image'
        self.assertNotIn('stack', self.budget())
        self.item['kind'] = 'video'
        self.settings.layers = [layer()]
        self.assertNotIn('stack', self.budget())


if __name__ == '__main__':
    unittest.main()
