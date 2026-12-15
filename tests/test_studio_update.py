"""Exercise update boundaries without opening the desktop or requiring GitHub."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))
sys.path.insert(0, str(ROOT / "app"))
import incremental_update as tool
import studio_update as update


class Updates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.old = "v1.5.0-preview.13"
        self.new = "v1.5.0-preview.14"
        self.url = f"https://github.com/{update.REPO}/releases/download/{self.new}/DLSS-Studio-{self.new}-Update.zip"

    def patch(self):
        required = {}
        for name in update.REQUIRED:
            p = self.root / name
            p.parent.mkdir(exist_ok=True, parents=True)
            p.write_bytes(name.encode())
            required[name] = tool.digest(p)
        fresh = self.root / "fresh"
        for root, tag in [(self.root, self.old), (fresh, self.new)]:
            (root / "app/web").mkdir(parents=True, exist_ok=True)
            (root / update.VERSION).write_text(json.dumps({"version": tag, "requires": required}))
            for name in ["app/serve_local.py", "app/web/index.html", "app/studio_update.py", "DLSS Studio.exe"]:
                (root / name).write_bytes(tag.encode())
        (self.root / "manifest.json").write_text(json.dumps({
            name.relative_to(self.root).as_posix(): {"sha256": tool.digest(name)}
            for name in self.root.rglob("*") if name.is_file() and not name.is_relative_to(fresh)}))
        patch = self.root / "patch.zip"
        tool.create(fresh, patch)
        return patch

    def record(self, data):
        return {"tag_name": self.new, "prerelease": True, "assets": [{
            "name": self.url.split("/")[-1], "browser_download_url": self.url,
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(), "size": len(data)}]}

    def test_offline_and_rate_limits_identify_the_next_step(self):
        url = "https://api.github.com/"
        for failure, expected in [(update.urllib.error.URLError("offline"), "检查网络"),
                                  (TimeoutError(), "检查网络"),
                                  (update.urllib.error.HTTPError(url, 429, "limit", {}, None), "稍后")]:
            with mock.patch.object(update.urllib.request, "urlopen", side_effect=failure):
                with self.assertRaisesRegex(ValueError, expected):
                    update.get(url, 1024)

    def test_version_and_source(self):
        self.assertGreater(update.rank("v1.5.0"), update.rank(self.new))
        self.assertGreater(update.rank(self.new), update.rank("v1.5.0-preview.9"))
        with self.assertRaises(ValueError):
            update.rank(self.new + " -c other")
        record = self.record(b"test")
        def discover(version):
            with mock.patch.object(update, "get", return_value=json.dumps([record]).encode()):
                return update.discover(version)
        self.assertFalse(discover("v1.4.0")["available"])
        self.assertFalse(discover(self.new)["available"])
        self.assertFalse(discover(self.old)["manual"])
        record["assets"][0]["browser_download_url"] = "https://example.org/test.zip"
        self.assertTrue(discover(self.old)["manual"])
        record["draft"] = True
        self.assertFalse(discover(self.old)["available"])

    def test_download_integrity_and_payload_only(self):
        data = self.patch().read_bytes()
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("patch.zip", data)
            archive.writestr("../ignored.exe", b"never executed")
        payload = output.getvalue()
        api = json.dumps([self.record(payload)]).encode()
        with mock.patch.object(update, "get", side_effect=[api, payload[:-1] + b"X"]):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                update.prepare(self.root, tool, self.new)
        self.assertFalse((self.root / "updates").exists())
        with mock.patch.object(update, "get", side_effect=[api, payload]):
            sha = update.prepare(self.root, tool, self.new)
        self.assertEqual((self.root / ("updates/pending/" + sha + ".zip")).read_bytes(), data)
        self.assertFalse(list(self.root.rglob("ignored.exe")))

    def test_runtime_downgrade_and_local_modifications(self):
        data = self.patch().read_bytes()
        with self.assertRaisesRegex(ValueError, "版本不匹配"):
            update.inspect_patch(self.root, tool, data, self.old)
        (self.root / "app/web/index.html").write_bytes(b"custom")
        with self.assertRaisesRegex(ValueError, "本地文件"):
            update.inspect_patch(self.root, tool, data, self.new)
        (self.root / "runtime/python.exe").write_bytes(b"incompatible")
        with self.assertRaisesRegex(ValueError, "运行环境"):
            update.inspect_patch(self.root, tool, data, self.new)

    def test_failed_import_rolls_back_and_keeps_history(self):
        patch = self.patch()
        history = self.root / "app/studio-state.json"
        history.write_bytes(b"preserved")
        before = (self.root / "manifest.json").read_bytes()
        with mock.patch.object(update, "postcheck", side_effect=ImportError):
            with self.assertRaisesRegex(RuntimeError, "自动恢复"):
                update.apply(self.root, tool, patch, tool.digest(patch), self.new)
        self.assertEqual(update.installed(self.root, tool), self.old)
        self.assertEqual(history.read_bytes(), b"preserved")
        self.assertEqual((self.root / "manifest.json").read_bytes(), before)
        self.assertIsNone(update.latest_revision(self.root, tool))


if __name__ == "__main__":
    unittest.main()
