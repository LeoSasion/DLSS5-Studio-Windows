import sys
import os
from unittest.mock import patch
import tempfile
import unittest
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from runtime_identity import RuntimeIdentity, DRIVER_MAPPING, OTA_CONFIGS, pending_ota_only


class RuntimeIdentityTests(unittest.TestCase):
    def test_only_driver_config_writes_extend_successful_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            system, local = root / "system", root / "local"
            identity = RuntimeIdentity(root, [], [system, local])
            self.assertFalse(RuntimeIdentity(root, [], []).driver_write_pending())
            for name in (*OTA_CONFIGS, DRIVER_MAPPING):
                path = local / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")
                self.assertFalse(identity.driver_write_pending())
                path = system / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")
                self.assertTrue(identity.driver_write_pending())
                if name == DRIVER_MAPPING:
                    path.write_bytes(b'{"model":')
                    self.assertTrue(identity.driver_write_pending())
                path.write_bytes(b'{"model": 1}')
                self.assertFalse(identity.driver_write_pending())

    def test_same_size_same_time_replacement_invalidates_digest_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dll = root / "driver.dll"
            dll.write_bytes(b"old")
            stamp = dll.stat().st_mtime_ns
            identity = RuntimeIdentity(root, [], [])
            with patch("runtime_identity.windows_file_version", side_effect=["v1", "v2"]) as get_version:
                before = identity.file(dll)
                for _ in range(3):
                    self.assertEqual(identity.file_version(dll, identity.file(dll)), "v1")
                get_version.assert_called_once()
                replacement = root / "new.dll"
                replacement.write_bytes(b"new")
                os.utime(replacement, ns=(stamp, stamp))
                replacement.replace(dll)
                after = identity.file(dll)
                self.assertNotEqual(before["sha256"], after["sha256"])
                self.assertEqual(identity.file_version(dll, after), "v2")

    def test_transient_model_mapping_is_not_a_new_weight_identity(self):
        with tempfile.TemporaryDirectory(prefix="dlss-mapping-") as temp:
            root = Path(temp)
            models = root / "models"
            models.mkdir()
            mapping = models / "nvngx_mapping.json"
            mapping.write_text('{"model": "fixture-v1"}', encoding="utf-8")
            config = models / "nvngx_server_config.txt"
            config.write_text('model=fixture-v1', encoding="utf-8")
            identity = RuntimeIdentity(root, [], [models])
            stable = identity.models()
            mapping.write_bytes(b"")
            config.write_bytes(b"")
            restore = threading.Thread(target=lambda: (time.sleep(.05), mapping.write_text('{"model": "fixture-v1"}', encoding="utf-8"),config.write_text('model=fixture-v1', encoding="utf-8")))
            restore.start()
            try:
                self.assertEqual(identity.models(), stable)
            finally:
                restore.join()
            mapping.write_bytes(b"")
            self.assertFalse(identity.models()["stable"])

    def test_driver_ota_rewrites_do_not_retire_the_installed_models(self):
        with tempfile.TemporaryDirectory() as tmp, patch("runtime_identity.time.sleep"):
            root = Path(tmp)
            models = root / "models"
            tables = [models / path for path in sorted(OTA_CONFIGS)]
            for table in tables:
                table.parent.mkdir(parents=True, exist_ok=True)
                table.write_bytes(b"active")
            identity = RuntimeIdentity(root, [], [models])
            original = identity.models()
            self.assertTrue(original["stable"])
            for i in (0, 1):
                tables[i].write_bytes(b"")
                tables[1-i].write_bytes(b"refreshed")
                self.assertEqual(original, identity.models())
            with patch.object(identity, "file", return_value={"unavailable": True}):
                self.assertFalse(identity.models()["stable"])
            tables[0].unlink()
            self.assertNotEqual(original["digest"], identity.models()["digest"])
            tables[0].write_bytes(b"")
            # The same relative path inside the application is not driver metadata.
            self.assertFalse(RuntimeIdentity(root, [], [root / "absent", models]).models()["stable"])
            mapping = tables[0].with_name("nvngx_mapping.json")
            mapping.write_bytes(b'{"model": 1}')
            first = identity.models()
            mapping.write_bytes(b'{"model": 2}')
            self.assertNotEqual(first["digest"], identity.models()["digest"])
            (models / "weights.bin").write_bytes(b"")
            self.assertFalse(identity.models()["stable"])

    def test_post_only_selects_verified_frames_when_two_ota_files_alternate(self):
        a, b = sorted(OTA_CONFIGS)
        known = lambda name: {"name": name,"bytes": 4,"sha256": name}
        pending = lambda name: {"name": name,"unavailable": True,"changing": True}
        def runtime(first, second, model="weights.bin", driver="unchanged"):
            return {"model":{"stores":[{"store":0,"files":[first, second, known(model)]}]}, "driver":[{"sha256":driver}]}
        before = runtime(known(a), pending(b))
        after = runtime(pending(a), known(b))
        self.assertTrue(pending_ota_only(before, after))
        self.assertFalse(pending_ota_only(before, runtime(pending(a),known(b),model="new.bin")))
        self.assertFalse(pending_ota_only(before, runtime(pending(a),known(b),driver="changed")))
        self.assertFalse(pending_ota_only(runtime(known(a),known(b)), runtime(pending(a),{**known(b),"sha256":"changed"})))

    def test_pixel_environment_changes_retire_cache_but_ui_edits_do_not(self):
        with tempfile.TemporaryDirectory(prefix="dlss-identity-") as temp:
            root = Path(temp)
            (root / "out/dlss5/rtx50").mkdir(parents=True)
            (root / "out/dlss5/rtx50/nvngx_dlssnr.dll").write_bytes(b"nr fixture")
            (root / "out/video2dlssnr.exe").write_bytes(b"renderer fixture")
            driver = root / "nvcuda.dll"
            driver.write_bytes(b"driver one")
            models = root / "models"
            models.mkdir()
            model = models / "weights.bin"
            model.write_bytes(b"model one")
            (root / "nr_video.py").write_text("version one", encoding="utf-8")
            identity = RuntimeIdentity(root, [driver], [models])
            selected = SimpleNamespace(dll_dir=root / "out/dlss5/rtx50", luid="fixture", profile="rtx50", name="RTX fixture")
            before = identity.build(selected)
            (root / "web").mkdir()
            (root / "web/index.html").write_text("new appearance", encoding="utf-8")
            self.assertEqual(before["digest"], identity.build(selected)["digest"])
            driver.write_bytes(b"driver version two")
            after_driver = identity.build(selected)
            self.assertNotEqual(before["digest"], after_driver["digest"])
            model.write_bytes(b"new model weights")
            after_model = identity.build(selected)
            self.assertNotEqual(after_driver["digest"], after_model["digest"])
            (root / "nr_video.py").write_text("changed pixel pipeline", encoding="utf-8")
            self.assertNotEqual(after_model["digest"], identity.build(selected)["digest"])

    def test_install_location_is_not_a_pixel_identity(self):
        with tempfile.TemporaryDirectory(prefix="dlss-portable-identity-") as temp:
            identities = []
            for name in ("original", "moved"):
                root = Path(temp) / name
                (root / "out/dlss5/rtx50").mkdir(parents=True)
                (root / "out/dlss5/rtx50/nvngx_dlssnr.dll").write_bytes(b"same fixture")
                selected = SimpleNamespace(dll_dir=root / "out/dlss5/rtx50", luid="same", profile="rtx50", name="same")
                identities.append(RuntimeIdentity(root, [], []).build(selected))
            self.assertEqual(identities[0], identities[1])


if __name__ == "__main__":
    unittest.main()
