"""The packaging gate must detect source, binary and protocol drift before staging."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


module = Path(__file__).resolve().parents[1] / "packaging/engine_build.py"
spec = importlib.util.spec_from_file_location("engine_build", module)
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


class EngineBuildTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name) / "git checkout"
        self.engine = Path(workspace.name) / "external workspace/app/out"
        self.engine.mkdir(parents=True)
        for name in ("source/src/main.cpp", "source/forwarder/nvngx_fwd.cpp",
                     "source/third_party/stb/stb_image.h", "packaging/build_engine.py", "packaging/compile_engine_shaders.py"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"input\n")
        for name in engine.REQUIRED:
            (self.engine / name).write_bytes(name.encode())
        mock = patch.object(engine.subprocess, "check_output", return_value=json.dumps(engine.PROTOCOL).encode())
        self.probe = mock.start()
        self.addCleanup(mock.stop)
        engine.record_build(self.root, self.engine, engine.source_digest(self.root), "a" * 64)

    def test_external_workspace_binds_both_outputs_and_checkout_including_local_edits(self):
        expected = engine.verify_build(self.root, self.engine)
        self.assertEqual(expected["files"], engine.payload(self.engine))
        header = self.root / "source/third_party/stb/stb_image.h"
        header.write_bytes(b"input\r\n")
        engine.verify_build(self.root, self.engine)
        for path in [header, *(self.engine / name for name in engine.REQUIRED)]:
            with self.subTest(file=path.name):
                old = path.read_bytes()
                path.write_bytes(b"outside change")
                self.probe.reset_mock()
                with self.assertRaises(ValueError):
                    engine.verify_build(self.root, self.engine)
                self.probe.assert_not_called()
                path.write_bytes(old)

    def test_rejects_old_cache_protocol_or_missing_build_record(self):
        self.probe.return_value = json.dumps(dict(engine.PROTOCOL, video_nr_cache_version=2))
        with self.assertRaisesRegex(ValueError, "缓存版本"):
            engine.verify_build(self.root, self.engine)
        (self.engine / engine.MANIFEST).unlink()
        with self.assertRaisesRegex(ValueError, "build_engine.py"):
            engine.verify_build(self.root, self.engine)
