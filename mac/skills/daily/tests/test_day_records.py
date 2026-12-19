"""Receipt-bound private Daily input revisions."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("daily_records_test", SCRIPTS / "day_records.py")
records = importlib.util.module_from_spec(spec)
spec.loader.exec_module(records)
SCRATCH = Path(__file__).resolve().parents[4] / ".gjc"


class DayRecordsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.vault = Path(self.tmp.name)
        self.store = records.DayRecords(self.vault)
        self.date = "261014"
        self.record = {"version": 3, "date": self.date, "coverage": {"sessions": "unknown"}}
        self.revision = self.store.freeze(self.record)
        self.receipt = self.vault / "receipt.json"
        self.manifest = self.vault / "manifest.json"
        self.lease = SimpleNamespace(release="release1", epoch=1, active=True)
        def require_lease(lease, root, writer):
            if not lease.active:
                raise ValueError("inactive lease")
        self.core = SimpleNamespace(SCHEMA="fixture", require_lease=require_lease)
        self.write_receipt(self.revision)

    def write_receipt(self, revision):
        paths = ["Calendar/Daily/26-10/261014.md", "Calendar/Logs/261014.md"]
        files = []
        for relative in paths:
            path = self.vault / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(relative)
            files.append({"path": relative, "before_sha256": None, "after_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        manifest = {"schema": "fixture", "root": str(self.vault), "writer": "daily", "release": "release1", "moves": [],
                    "run_id": f"daily-{self.date}-{revision}", "files": files}
        self.manifest.write_text(json.dumps(manifest))
        manifest_hash = records.digest(json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
        self.receipt.write_text(json.dumps({"schema": "fixture", "run_id": manifest["run_id"], "release": "release1", "epoch": 1, "manifest_sha256": manifest_hash,
                                            "write_state": "applied", "conflicts": [], "files": files}))

    def commit(self, revision, expected, **kwargs):
        return self.store.commit(self.date, revision, self.receipt, expected, manifest_path=self.manifest,
                                 core=self.core, lease=self.lease, **kwargs)

    def test_inactive_or_changed_release_refuses_pointer(self):
        with self.store.locked(self.date):
            self.lease.active = False
            with self.assertRaisesRegex(ValueError, "inactive"):
                self.commit(self.revision, None)
            self.lease.active = True
            self.lease.release = "new-release"
            with self.assertRaises(ValueError):
                self.commit(self.revision, None)
            self.assertIsNone(self.store.pointer(self.date))

    def test_reused_release_with_changed_epoch_refuses_unpublished_pointer(self):
        with self.store.locked(self.date):
            self.lease.epoch = 2
            with self.assertRaises(ValueError):
                self.commit(self.revision, None)
            self.assertIsNone(self.store.pointer(self.date))
            self.lease.epoch = True
            with self.assertRaises(ValueError):
                self.commit(self.revision, None)

    def test_committed_pointer_is_readable_after_epoch_change(self):
        with self.store.locked(self.date):
            pointer = self.commit(self.revision, None)
            self.lease.epoch = 2
            self.assertEqual(self.commit(self.revision, None), pointer)
        self.assertEqual(self.store.read(self.date), self.record)

    def test_receipt_gates_pointer_and_replay_is_idempotent(self):
        self.assertIsNone(self.store.read(self.date))
        with self.store.locked(self.date):
            pointer = self.commit(self.revision, None)
            self.assertEqual(self.commit(self.revision, None), pointer)
        self.assertEqual(self.store.read(self.date), self.record)

    def test_wrong_receipt_and_changed_pair_never_advance(self):
        (self.vault / "Calendar/Logs/261014.md").write_text("changed")
        with self.store.locked(self.date), self.assertRaisesRegex(ValueError, "does not match"):
            self.commit(self.revision, None)
        self.assertIsNone(self.store.pointer(self.date))

    def test_correction_requires_explicit_cas(self):
        with self.store.locked(self.date):
            self.commit(self.revision, None)
        second = self.store.freeze(dict(self.record, coverage={"sessions": "complete"}))
        self.receipt = self.vault / "correction-receipt.json"
        self.manifest = self.vault / "correction-manifest.json"
        self.write_receipt(second)
        with self.store.locked(self.date):
            with self.assertRaisesRegex(RuntimeError, "concurrently"):
                self.commit(second, None, correction=True)
            with self.assertRaisesRegex(ValueError, "explicit"):
                self.commit(second, self.revision)
            self.commit(second, self.revision, correction=True)
        self.assertEqual(self.store.pointer(self.date)["previous"], self.revision)

    def test_receipt_must_match_release_manifest_and_all_files(self):
        original = json.loads(self.receipt.read_text())
        for change in ({"schema": "wrong"}, {"release": "wrong"}, {"epoch": None}, {"epoch": True},
                       {"epoch": "1"}, {"manifest_sha256": "0" * 64}, {"files": original["files"][:1]}):
            with self.subTest(change=change):
                self.receipt.write_text(json.dumps({**original, **change}))
                with self.store.locked(self.date), self.assertRaises(ValueError):
                    self.commit(self.revision, None)
                self.assertIsNone(self.store.pointer(self.date))

    def test_missing_provider_stays_unknown_and_inputs_are_hashed(self):
        source = {"github": {"status": "error"}, "sessions": {"status": "error"},
                  "slack": {self.date: {"status": "done"}},
                  "summaries": {self.date: {"overview": "unknown", "projects": []}}, "knowledge_links": []}
        record = records.from_snapshot(source, self.date)
        self.assertEqual(record["coverage"]["operations"], "unknown")
        self.assertEqual(record["coverage"]["sessions"], "error")
        self.assertIsNone(record["effort_matches"])
        self.assertEqual(len(record["input_hashes"]["sessions"]), 64)
