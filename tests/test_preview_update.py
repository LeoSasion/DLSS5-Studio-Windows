import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging'))
import apply_nvidia_preview as update


class PreviewUpdateTests(unittest.TestCase):
    def test_rerun_after_locked_file_keeps_both_previous_versions_readable(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            installer = root / 'apply-preview.py'
            media = root / 'ffmpeg.zip'
            with zipfile.ZipFile(media, 'w') as archive:
                archive.writestr('ffmpeg.exe', b'new ffmpeg')
            patch_dir = root / 'preview-update'
            payload = patch_dir / 'files'
            payload.mkdir(parents=True)
            server, launcher, tool = "app/serve_local.py", "DLSS Studio.exe", "app/out/ffmpeg.exe"
            wanted = {server: b'new server', launcher: b'new launcher', tool: b'new ffmpeg',
                      "launcher-source/DesktopShell.cs": b"shell",
                      "launcher-source/StudioService.cs": b"service",
                      "tools/components.py": b"components", "tools/incremental_update.py": b"updater",
                      "app/out/engine-build.json": b"{}", "app/out/video2dlssnr.exe": b"engine",
                      "app/out/nvngx.dll_dlssnr.dll": b"forwarder", "技术说明.md": b"docs",
                      "app/web/workbench-core.js": b"ui", "app/studio_cleanup.py": b"cleanup"}
            for name in wanted:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                if name not in ("app/out/engine-build.json", "app/web/workbench-core.js", "app/studio_cleanup.py"):
                    (root / name).write_bytes(b'old ' + name.encode())
                if name != tool:
                    (payload / name).parent.mkdir(parents=True, exist_ok=True)
                    (payload / name).write_bytes(wanted[name])
            manifest = root / "manifest.json"
            untouched = "runtime/Lib/kept.whl"
            original = {untouched: {"bytes": 1, "sha256": "retained"}, server: {"bytes": 0, "sha256": "old"}}
            manifest.write_text(json.dumps(original), encoding="utf-8")
            spec = {'base': {name: update.digest(root / name) for name in (server, launcher)},
                    'files': {name: hashlib.sha256(content).hexdigest() for name, content in wanted.items()},
                    'ffmpeg': {'sha256': update.digest(media), 'paths': {tool: 'ffmpeg.exe'}}}
            (patch_dir / 'patch.json').write_text(json.dumps(spec), encoding='utf-8')
            replace = Path.replace

            def locked(path, target):
                if target.name == launcher:
                    raise PermissionError(target)
                return replace(path, target)

            with patch.object(update, '__file__', str(installer)), patch.object(sys, 'argv', [str(installer), '--ffmpeg-archive', str(media)]):
                with patch.object(Path, 'replace', locked), self.assertRaisesRegex(SystemExit, 'Close DLSS Studio and rerun'):
                    update.main()
                marker = patch_dir / ".installing"
                self.assertTrue(marker.exists())
                self.assertEqual((root / server).read_bytes(), wanted[server])
                self.assertEqual((root / launcher).read_bytes(), b'old DLSS Studio.exe')
                self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), original)
                old = (root / tool).read_bytes()
                (root / tool).write_bytes(b"modified externally")
                with self.assertRaisesRegex(SystemExit, "File changed"):
                    update.main()
                self.assertEqual((root / tool).read_bytes(), b"modified externally")
                (root / tool).write_bytes(old)
                def locked_manifest(path, target):
                    if target == manifest:
                        raise PermissionError(target)
                    return replace(path, target)
                with patch.object(Path, 'replace', locked_manifest), self.assertRaisesRegex(SystemExit, "manifest.json"):
                    update.main()
                self.assertTrue(marker.exists())
                self.assertEqual((root / launcher).read_bytes(), wanted[launcher])
                self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), original)
                update.main()
                self.assertFalse(marker.exists())
                digest = update.digest(manifest)
                update.main()
                self.assertEqual(update.digest(manifest), digest)
            self.assertEqual({name: (root / name).read_bytes() for name in wanted}, wanted)
            entries = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(entries.pop(untouched), original[untouched])
            self.assertEqual(entries, {name: {"bytes": len(data), "sha256": spec["files"][name]}
                                       for name, data in wanted.items()})

    def test_invalid_manifest_does_not_touch_the_installation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "manifest.json").write_text("[]")
            with self.assertRaisesRegex(SystemExit, "Invalid portable manifest"):
                update.update_manifest(root, root, {}, {})
            self.assertEqual((root / "manifest.json").read_text(), "[]")

    @unittest.skipUnless(os.name == "nt", "Windows junction protection")
    def test_tool_directory_redirect_is_refused_even_within_package(self):
        import _winapi
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            private = root / "app/uploads"
            private.mkdir(parents=True)
            tools = root / "tools"
            _winapi.CreateJunction(str(private), str(tools))
            try:
                with self.assertRaisesRegex(SystemExit, "Unexpected update path"):
                    update.checked_path(root, "tools/incremental_update.py")
                self.assertEqual(list(private.iterdir()), [])
            finally:
                tools.rmdir()

    def test_protected_preview_destinations(self):
        for name in ("app/ui_out/result.mp4", "app/uploads/input.png", "app/web/../studio-state.json",
                     "app/out/dlss5/rtx50/nvngx_dlssnr.dll", "app/studio-state.json", "desktop-profile/settings",
                     "tools/unrelated.py", "launcher-source/Other.cs", "manifest.json", "runtime/python.exe",
                     "updates/history/rollback.json", "app/out/nvidia-fruc/tool.exe"):
            self.assertFalse(update.allowed(name), name)
