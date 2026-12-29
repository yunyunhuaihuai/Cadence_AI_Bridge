"""Run from workspace: python -B tests/test_mirror_v312.py"""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import export
import mirror_publish as mirror


class MirrorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.current = self.root / "current"
        self.src = self.root / "src"
        (self.src / "LIB").mkdir(parents=True)
        self.source = self.src / "LIB/a.pad"
        self.out = self.current / "LIB/a.txt"
        self.snapshots = self.root / "snapshots"
        self.first = self.make(1, "success")
        self.second = self.make(2)
        self.stats = self.publish(self.first)

    def make(self, n, status=None):
        path = self.snapshots / f"20261228T00000{n}-abcde012"
        path.mkdir(parents=True)
        outputs = {}
        if status == "success":
            file = path / "LIB/a.txt"
            file.parent.mkdir()
            file.write_bytes(b"data")
            outputs["LIB/a.txt"] = mirror.sha256_file(file)
        row = dict(source_path="LIB/a.pad", module="LIB", status=status, outputs_sha256=outputs)
        export.write_json(path / "manifest.json", dict(version=path.name, project="test",
                          outputs_sha256=outputs, entries=[row] if status else []))
        return path

    def publish(self, path, prev=None, sha=None):
        return mirror.publish_snapshot_to_mirror(path, self.current, self.root / "stage",
                 previous_snapshot=prev, source_root=self.src, previous_sha=sha)

    def test_removed_and_unmanaged(self):
        note = self.current / "note.pdf"
        note.write_bytes(b"mine")
        (self.current / "manifest.json").write_text('{"entries":[],"outputs_sha256":{"note.pdf":"fake"}}')
        self.assertEqual(self.publish(self.second, self.first)["deleted"], 1)
        self.assertFalse(self.out.exists())
        self.assertEqual(note.read_bytes(), b"mine")

    def test_existing_source(self):
        self.source.touch()
        self.assertEqual(self.publish(self.second, self.first)["deleted"], 0)

    def test_changed_old_output(self):
        self.out.write_bytes(b"edited")
        self.assertEqual(self.publish(self.second, self.first)["deleted"], 0)

    def test_no_history(self):
        self.assertEqual(self.publish(self.second)["deleted"], 0)

    def test_failed_twice(self):
        prev, stats = self.first, self.stats
        for i in (3, 4):
            snap = self.make(i, "failed")
            stats = self.publish(snap, prev, stats["manifest_sha256"])
            entry = json.loads((self.current / "manifest.json").read_bytes())["entries"][0]
            self.assertTrue(entry["published_stale"])
            self.assertEqual(entry["preserved_outputs"], ["LIB/a.txt"])
            self.assertTrue(self.out.exists())
            prev = snap

    def test_manifest_and_repair(self):
        args = self.current, self.first.name, self.first, self.stats["manifest_sha256"]
        m = self.current / "manifest.json"
        before = self.out.stat().st_mtime_ns
        data = json.loads(m.read_bytes())
        data["status"] = "modified"
        export.write_json(m, data)
        self.assertTrue(mirror.check_mirror_needs_repair(*args)[0])
        self.assertEqual(self.publish(self.first)["updated"], 1)
        self.assertFalse(mirror.check_mirror_needs_repair(*args)[0])
        self.assertEqual(before, self.out.stat().st_mtime_ns)
        self.out.unlink()
        self.assertTrue(mirror.check_mirror_needs_repair(*args)[0])
        self.assertEqual(self.publish(self.first)["updated"], 1)

    def test_retention(self):
        self.make(3)
        (self.snapshots / "notes").mkdir()
        state = dict(cloud_version=self.first.name)
        cfg = dict(project="test", publish_dir="mirror")
        expired = lambda: list(export.expired_snapshots(self.snapshots, state, cfg))
        self.assertEqual(expired(), [self.first])
        cfg["sync_enabled"] = True
        self.assertEqual(expired(), [])
        cfg["sync_enabled"] = False
        state["published_version"] = self.first.name
        self.assertEqual(expired(), [])

    def test_backoff(self):
        keep = {"LIB|a|padstack|LIB/a.pad": {}, "SCH|design|drc|SCH/a.dsn": {}}
        self.assertEqual(export.active_backoff(dict(keep, **{"LIB|b|padstack|LIB/b.pad": {}}),
                                              {"a.pad": "sha"}), keep)


if __name__ == "__main__":
    unittest.main()
