import io
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import nvidia_video as nv
from studio_cache import canonical_settings
import video_pipeline as vp


class NvidiaVideoTests(unittest.TestCase):
    def test_missing_artifacts_disable_only_the_affected_features(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fruc = root / 'studio-fruc.exe'
            libs = root / 'nvvfx/libs'
            libs.mkdir(parents=True)
            for name in nv.VFX_IMPORTS:
                dependency = root / name
                dependency.parent.mkdir(parents=True, exist_ok=True)
                dependency.touch()
            for name in nv.VFX_BINARIES:
                (libs / name).touch()
            with patch.object(nv, 'RUNTIME', root), patch.object(nv, 'FRUC', fruc):
                self.assertEqual(nv.capabilities('rtx30'), {'upscale':True, 'interpolation':None})
                self.assertEqual(nv.capabilities('rtx40'), {'upscale':True, 'interpolation':'vfg'})
                self.assertEqual(nv.capabilities('rtx50'), {'upscale':True, 'interpolation':'vfg'})
                fruc.touch()
                fruc.with_name('NvOFFRUC.dll').touch()
                self.assertEqual(nv.capabilities('rtx30'), {'upscale':True, 'interpolation':'fruc'})
                (libs / 'nvVFXVideoFrameGeneration.dll').unlink()
                self.assertEqual(nv.capabilities('rtx50'), {'upscale':True, 'interpolation':None})
                lock_extension = root / nv.VFX_IMPORTS[-1]
                self.assertIn(lock_extension, nv.effect_files('vfg'))
                lock_extension.unlink()
                self.assertEqual(nv.capabilities('rtx50'), {'upscale':False, 'interpolation':None})
                self.assertEqual(nv.capabilities('rtx30'), {'upscale':False, 'interpolation':'fruc'})

    def test_fractional_pts_with_offset_and_vfr_gap(self):
        rate = {'rate':'30000/1001'}
        points = [round(15 + i * 1001 / 30000, 6) for i in range(300)]
        self.assertEqual(vp.double_rate(rate, points), '60000/1001')
        points[144] += .012
        self.assertIsNone(vp.double_rate(rate, points))

    def test_rounded_container_average_uses_verified_nominal_rate(self):
        source = {'rate': '48000000/1999999', 'nominal_rate': '24/1'}
        points = [round(index / 24, 6) for index in range(48)]
        self.assertEqual(vp.double_rate(source, points), '48')
        source['nominal_rate'] = '30/1'
        self.assertEqual(vp.double_rate(source, points), '96000000/1999999')

    def test_comparison_uses_actual_delivery_times_for_jittery_cfr(self):
        original = [0., .0421, .0838]
        src = {'rate':'24/1', 'fps':24}
        self.assertEqual(vp.double_rate(src, original), '48')
        self.assertEqual(vp.delivered_source_times(original, src, 'preserve', '48'), [0., .041667, .083333])
        self.assertEqual(vp.delivered_source_times(original, src, 'preserve'), original)

    def test_pause_preserves_original_segments_and_discards_incomplete_interpolation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            marker = root / 'pause'
            segment = root / 'segment.nut'
            segment.write_bytes(b'original segment')
            checkpoint = {'dimensions':[720, 480], 'pixel_format':'rgba', 'total_frames':2,
                          'segments':[{'path':segment.name, 'sha256':vp.digest(segment), 'frames':2, 'start':0, 'end':.1}]}
            src = {'fps':24,'w':720,'h':480,'matrix':'bt709','primaries':'bt709','trc':'bt709'}
            def request_pause(commands, *args, **kwargs):
                self.assertIn(f'scale=360:240:flags={vp.nv.SWS}', commands[0])
                self.assertEqual(commands[1][3:5], ['360', '240'])
                self.assertIn('360x240', commands[2])
                (root / 'doubled.partial.nut').write_bytes(b'incomplete')
                marker.touch()
                vp.check_interpolation(root, marker)
            with patch.object(nv, 'effect_files', return_value=[segment]), patch.object(vp, 'monitor_pipeline', side_effect=request_pause), \
                    patch.object(vp, 'emit'), patch.object(vp.shutil, 'disk_usage', return_value=SimpleNamespace(free=3*1024**3)):
                with self.assertRaises(vp.InterpolationPaused):
                    vp.interpolate_master(SimpleNamespace(pause_file=marker, _gpu_luid=''), src, checkpoint, root,
                                          'ffmpeg', 'ffprobe', 'vfg', '48', (360, 240))
            self.assertFalse((root / 'doubled.partial.nut').exists())
            self.assertEqual(segment.read_bytes(), b'original segment')

    def test_resume_reuses_verified_vfg_chunk_and_replaces_corrupt_payload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            marker = root / 'pause'
            factory = SimpleNamespace(pause_file=marker, _gpu_luid='')
            pairs = [{'path':f'{i}.nut', 'frames':2, 'sha256':str(i), 'start':i/12, 'end':(i+1)/12} for i in range(2)]
            checkpoint = {'dimensions':[8, 8], 'pixel_format':'rgba', 'total_frames':4, 'segments':pairs}
            src = {'fps':24, 'w':8, 'h':8, 'matrix':'bt709', 'primaries':'bt709', 'trc':'bt709'}
            calls = []
            def render(commands, count, offset, *_args, **_kwargs):
                self.assertEqual(commands[0][commands[0].index('-frames:v') + 1], '3' if offset == 0 else '2')
                self.assertIn('trim=end_frame=4', ' '.join(commands[2]))
                calls.append(offset)
                (root / 'doubled.partial.nut').write_bytes(b'verified bytes')
                if len(calls)==1:
                    marker.touch()
            with patch.object(nv,'effect_files',return_value=[]), patch.object(vp,'emit'), \
                    patch.object(vp,'monitor_pipeline',side_effect=render), \
                    patch.object(vp,'probe_checkpoint',return_value={'nb_read_frames':'4','width':8,'height':8}), \
                    patch.object(vp.shutil,'disk_usage',return_value=SimpleNamespace(free=3*1024**3)):
                def interpolate():
                    return vp.interpolate_master(factory, src, checkpoint, root, 'ffmpeg', 'ffprobe', 'vfg', '48', (8,8))
                with self.assertRaises(vp.InterpolationPaused):
                    interpolate()
                marker.unlink()
                self.assertEqual(interpolate()[1], 2)
                self.assertEqual(calls,[0,2])
                (root / 'doubled-00000.nut').write_bytes(b'corrupt')
                self.assertEqual(interpolate()[1], 2)
                self.assertEqual(calls,[0,2,0])

    def test_low_disk_reserve_rejects_interpolation(self):
        with patch.object(vp.shutil, 'disk_usage', return_value=SimpleNamespace(free=1024**3-1)):
            with self.assertRaises(vp.DiskSpacePaused):
                vp.check_interpolation(Path('.'), None)

    def test_toggle_invalidates_delivery_but_preserves_neural_cache(self):
        base = {'frame_interpolation':False, 'codec':'av1_nvenc'}
        changed = {**base, 'frame_interpolation':True}
        item = {'kind':'video'}
        self.assertNotEqual(canonical_settings(base, item), canonical_settings(changed, item))
        self.assertEqual(canonical_settings(base, item, neural=True), canonical_settings(changed, item, neural=True))

    def test_truncated_raw_frame_is_not_silently_accepted(self):
        with self.assertRaises(RuntimeError):
            list(nv.frames(io.BytesIO(b'123456789'), 4))
