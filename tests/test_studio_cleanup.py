"""Directory accounting, cleanup approval tokens, and reparse point boundaries."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import studio_cleanup as cleanup


class DirectoryScanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.outputs = self.root / "ui_out"
        self.uploads = self.root / "uploads"
        self.uploads.mkdir()
        self.first, self.second = "1" * 32, "2" * 32
        self.folder = self.outputs / self.first
        self.folder.mkdir(parents=True)
        self.jobs = {self.first: {"status": "done", "name": "版本甲"}}
        self.assets = {}
        self.request = SimpleNamespace(keep_job_ids=[], keep_asset_ids=[], include_results=True)

    def scan(self, leases=(), active=()):
        snapshot = cleanup.scope(self.request, self.jobs, self.assets, set(leases), set(active), 10000)
        return cleanup.scan(snapshot, self.outputs, self.uploads, self.request.include_results)

    def test_approval_signature_matches_original_walk_order_and_file_metadata(self):
        # The token format is public to a second request and must survive a code upgrade.
        names = ["Z.mp4", "a.mp4", "work/a.mp4", "work/断点/clip.mp4", "预览/a.mp4"]
        for name in reversed(names):
            path = self.folder / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(name.encode())
        expected = hashlib.sha256()
        size = 0
        for name in names:
            path = self.folder / name
            info = path.stat()
            size += info.st_size
            expected.update(json.dumps(["output", self.first, str(path.relative_to(self.folder)),
                                        [info.st_dev, info.st_ino], info.st_size, info.st_mtime_ns,
                                        info.st_nlink]).encode())
        entries = [{"id": self.first, "kind": "result", "name": "版本甲", "bytes": size,
                    "logical_bytes": size, "record_only": False}]
        expected.update(json.dumps([True, entries], sort_keys=True).encode())
        preview = self.scan()
        self.assertEqual(preview["items"], entries)
        self.assertEqual(preview["preview_token"], expected.hexdigest())
        self.assertEqual(preview, self.scan())
        old = self.folder / names[0]
        old_info = old.stat()
        same_size = self.root / "new.mp4"
        same_size.write_bytes(b"x" * old_info.st_size)
        os.utime(same_size, ns=(old_info.st_atime_ns, old_info.st_mtime_ns))
        same_size.replace(old)
        self.assertNotEqual(self.scan()["preview_token"], preview["preview_token"])

    def test_logical_sizes_and_reclaimable_bytes_follow_live_hard_links(self):
        other = self.outputs / self.second
        other.mkdir()
        self.jobs[self.second] = {"status": "done"}
        original = self.folder / "part"
        original.write_bytes(b"x")
        (self.folder / "alias").hardlink_to(original)
        (other / "alias").hardlink_to(original)
        original.write_bytes(b"longer")
        self.assertEqual(cleanup.folder_bytes(self.outputs), 18)
        self.assertEqual(cleanup.reclaimable_bytes(self.folder), 0)
        all_jobs = self.scan()
        self.assertEqual([(row["logical_bytes"], row["bytes"]) for row in all_jobs["items"]],
                         [(12, 0), (6, 6)])
        self.assertEqual(self.scan(leases=[self.second])["bytes"], 0)
        (self.root / "retained").hardlink_to(original)
        retained = self.scan()
        self.assertNotEqual(retained["preview_token"], all_jobs["preview_token"])
        self.assertEqual(retained["bytes"], 0)
        (self.root / "retained").unlink()
        (other / "alias").unlink()
        self.assertEqual(cleanup.reclaimable_bytes(self.folder), 6)

    def test_scope_keeps_active_favorite_resume_and_orphan_directories(self):
        self.request.include_results = False
        self.jobs.update({self.second: {"status": "cancelled"}, "3" * 32: {"status": "paused"},
                          "4" * 32: {"status": "error", "resume_supported": True},
                          "5" * 32: {"status": "running", "asset_id": "a" * 32},
                          "6" * 32: {"status": "error", "favorite": True}})
        self.assets = {"a" * 32: {}, "b" * 32: {}, "c" * 32: {"created_at": 9999},
                       "d" * 32: {"preview_status": "preparing"}}
        (self.outputs / ("f" * 32)).mkdir()
        (self.uploads / ("e" * 32)).mkdir()
        plan = self.scan(active=["b" * 32])
        self.assertEqual(plan["protected_orphans"], 2)
        self.assertEqual([(i["id"], i["record_only"]) for i in plan["items"]], [(self.second, True)])
        (self.outputs / self.second).mkdir()
        fresh = self.scan(active=["b" * 32])
        self.assertFalse(fresh["items"][0]["record_only"])
        self.assertNotEqual(plan["preview_token"], fresh["preview_token"])

    def test_each_file_has_one_metadata_lookup_and_stat_races_do_not_authorize_removal(self):
        committed = self.folder / "done"
        committed.write_bytes(b"done")
        partial = self.folder / "partial"
        partial.write_bytes(b"partial")
        original = os.lstat
        for operation in (lambda: cleanup.folder_bytes(self.folder), self.scan,
                          lambda: cleanup.reclaimable_bytes(self.folder)):
            with patch.object(os, "lstat", wraps=original) as calls:
                operation()
            self.assertEqual(sum(Path(c.args[0]) == committed for c in calls.call_args_list), 1)

        def renamed(path, *args, **kwargs):
            if Path(path) == partial:
                raise FileNotFoundError(path)
            return original(path, *args, **kwargs)

        with patch.object(os, "lstat", side_effect=renamed):
            self.assertEqual(cleanup.folder_bytes(self.folder), 4)
            with self.assertRaises(FileNotFoundError):
                self.scan()
            with self.assertRaises(FileNotFoundError):
                cleanup.reclaimable_bytes(self.folder)

    def test_top_level_and_nested_redirects_are_excluded(self):
        external = self.root / "retained"
        external.mkdir()
        (external / "private").write_bytes(b"must not be counted")
        for target in (self.folder / "nested", self.outputs / self.second, self.uploads / ("e" * 32)):
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(external), str(target))
                self.addCleanup(target.rmdir)
            else:
                target.symlink_to(external, target_is_directory=True)
                self.addCleanup(target.unlink)
        self.jobs[self.second] = {"status": "done"}
        self.assertEqual(cleanup.folder_bytes(self.outputs), 0)
        self.assertEqual(cleanup.reclaimable_bytes(self.folder), 0)
        plan = self.scan()
        self.assertEqual(plan["protected_orphans"], 0)
        self.assertEqual([i["id"] for i in plan["items"]], [self.first])
        self.assertEqual(plan["bytes"], 0)
