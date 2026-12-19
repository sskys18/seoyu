"""Offline import freezes old notes without creating Daily output."""
import importlib.util
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("daily_import_test", SCRIPTS / "import_daily_history.py")
importer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(importer)
core_spec = importlib.util.spec_from_file_location("daily_import_core", SCRIPTS.parents[3] / "oci-gajaeway/knowledge/vault-pipeline/vault.py")
core = importlib.util.module_from_spec(core_spec)
sys.modules[core_spec.name] = core
core_spec.loader.exec_module(core)
SCRATCH = Path(__file__).resolve().parents[4] / ".gjc"


def commit_fixture(vault):
    subprocess.run(["git", "-C", str(vault), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(vault), "add", "."], check=True)
    subprocess.run(["git", "-C", str(vault), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "-qm", "fixture"], check=True)


SOURCE_COMMIT = "b" * 40


class ImportTests(unittest.TestCase):
    def test_main_requires_rows_only_on_oci_layout(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            stage = Path(directory).resolve()
            source, target, runtime = stage / "source", stage / "target", stage / "runtime"
            for path in (source, target, runtime):
                path.mkdir()
            (target / "Efforts").mkdir()
            (target / "Efforts/_aliases.yaml").write_text("Alpha: {}\n")
            partial = target / "Calendar/Daily/26-10/261015.md"
            partial.parent.mkdir(parents=True)
            partial.write_text("---\ntype: daily\ndate: 2026-10-15\ndaily_schema: 2\n"
                               "stats: {github: null, slack: null, sessions: null}\n---\n# partial\n")
            (source / "261013.md").write_text("---\ntype: daily\ndate: 2026-10-13\n---\n# 261013\n")
            commit_fixture(source)
            commit_fixture(target)
            source_commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
            final_tree = subprocess.check_output(["git", "-C", str(target), "rev-parse", "HEAD^{tree}"], text=True).strip()
            anchor = {"release_id": "release", "pins": {"old_commit": source_commit, "final_tree": final_tree}}
            hold = runtime / "release-hold.json"
            hold.write_text(json.dumps({"schema": "knowledge-release-hold/1", "release_id": "release",
                                        "held_at": "2026-12-05T00:00:00Z", "allow": ["crosswalk"]}))
            hold.chmod(0o400)
            db_path = runtime / "index.db"
            with sqlite3.connect(db_path) as db:
                db.execute("CREATE TABLE source_snapshots(input_digest TEXT PRIMARY KEY, payload_json TEXT)")
            class Lease:
                def __init__(self):
                    self.vault = str(target)
                    self.db = str(db_path)
                    self.runtime = str(runtime)
                    self.writer = "migration"
                    self.maintenance = True
                    self.release = "release"
                    self.epoch = "epoch"
            @contextlib.contextmanager
            def lease(*args, **kwargs):
                yield Lease()
            oci_layout = [True]  # row receipts bind only the OCI history index; the Mac importer needs none
            args = ["--runtime", str(runtime), "--cutover-date", "261015", "--source-repo", str(source),
                    "--target-vault", str(target), "--source-commit", source_commit]
            with patch.object(importer.render_daily, "_load_configured_runtime", return_value=(stage, core)), \
                 patch.object(core, "write_lease", lease), patch.object(core, "_Lease", Lease), \
                 patch.object(core, "require_lease"), \
                 patch.object(core, "_crosswalk_rows_applicable", side_effect=lambda lease: oci_layout[0]), \
                 patch.object(core, "_runtime_documents", return_value=({"crosswalk": anchor}, {})), \
                 contextlib.redirect_stdout(io.StringIO()):
                anchor["pins"]["final_tree"] = "0" * 40
                with self.assertRaisesRegex(core.KnowledgeError, "not the final published tree"):
                    importer.main(args)
                anchor["pins"]["final_tree"] = final_tree
                hold.chmod(0o600)
                hold.write_text(json.dumps({"schema": "knowledge-release-hold/1", "release_id": "other",
                                            "held_at": "2026-12-05T00:00:00Z", "allow": ["crosswalk"]}))
                hold.chmod(0o400)
                with self.assertRaisesRegex(core.KnowledgeError, "hold binding mismatch"):
                    importer.main(args)
                hold.chmod(0o600)
                hold.write_text(json.dumps({"schema": "knowledge-release-hold/1", "release_id": "release",
                                            "held_at": "2026-12-05T00:00:00Z", "allow": ["crosswalk"]}))
                hold.chmod(0o400)
                with sqlite3.connect(db_path) as db:
                    db.execute("INSERT INTO source_snapshots VALUES ('old', 'original')")
                (runtime / "crosswalk-evidence").mkdir()
                (runtime / "crosswalk-evidence/manifest.json").write_text("{}")
                with self.assertRaisesRegex(core.KnowledgeError, "row receipt unavailable"):
                    importer.main(args)
                self.assertFalse((target / ".gjc").exists())
                oci_layout[0] = False
                self.assertEqual(importer.main(args), 0)
            store = importer.day_records.DayRecords(target, create=False)
            self.assertEqual(store.read("261013")["origin"], "daily-import")
            self.assertTrue((store.root / "cutover.json").is_file())
            self.assertFalse((runtime / "state/crosswalk-rows.json").exists())

    def test_main_publishes_import_to_the_bound_vault_store(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            stage = Path(directory)
            source, target = stage / "vault", stage / "vault-v1"
            source.mkdir()
            target.mkdir()
            (target / "Efforts").mkdir()
            (target / "Efforts/_aliases.yaml").write_text("Alpha: {}\n")
            (source / "261013.md").write_text("---\ntype: daily\ndate: 2026-10-13\n---\n# 261013\n")
            commit_fixture(source)
            commit_fixture(target)
            class Lease:
                vault = str(target)
            class Core:
                authorized = False
                is_partial_current_note = staticmethod(core.is_partial_current_note)
                _daily_target_commit = staticmethod(lambda lease: "a" * 40)
                _daily_source_commit = staticmethod(lambda lease: SOURCE_COMMIT)
                @staticmethod
                @contextlib.contextmanager
                def write_lease(*args, **kwargs):
                    yield Lease()
                @staticmethod
                def issue_daily_cutover_authorization(ledger_path, lease):
                    assert json.loads(ledger_path.read_bytes())["cutover_partial"] is None
                    Core.authorized = True
                @staticmethod
                def issue_daily_import_receipt(ledger_path, date, lease):
                    assert Core.authorized
                    ledger_bytes = ledger_path.read_bytes()
                    ledger = json.loads(ledger_bytes)
                    row = next(row for row in ledger["days"] if row["date"] == date)
                    receipt = {"schema": "daily-import/1", "kind": "daily-import", "date": date,
                               "cutover_date": ledger["cutover_date"], "ledger_sha256": importer.day_records.digest(ledger_bytes),
                               "target_root": str(target), **{key: row[key] for key in ("source_path", "original_path", "source_sha256", "revision_sha256")}}
                    path = target / ".gjc/evidence/daily-records/import-receipts" / receipt["ledger_sha256"] / (date + ".json")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(receipt))
                @staticmethod
                def verify_daily_import_receipt(ledger_path, date, receipt_path, vault):
                    return json.loads(receipt_path.read_bytes())
            with patch.object(importer, "_verify_pin"), \
                 patch.object(importer.render_daily, "_load_configured_runtime", return_value=(stage, Core)), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(importer.main(["--runtime", str(stage), "--cutover-date", "261015",
                                                "--source-repo", str(source), "--target-vault", str(target),
                                                "--source-commit", SOURCE_COMMIT]), 0)
            store = importer.day_records.DayRecords(target, create=False)
            self.assertEqual(store.read("261013")["origin"], "daily-import")
            self.assertTrue((store.root / "days/261013.json").is_file())
            self.assertFalse((stage / "daily-import/days/261013.json").exists())

    def test_cutover_partial_binds_exact_bytes_and_is_not_imported(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            source, target = root / "source", root / "target"
            source.mkdir()
            target.mkdir()
            (target / "Efforts").mkdir()
            (target / "Efforts/_aliases.yaml").write_text("Alpha: {}\n")
            (source / "261015.md").write_text("cutover source must not be imported\n")
            commit_fixture(source)
            commit_fixture(target)
            note = target / "Calendar/Daily/26-10/261015.md"
            note.parent.mkdir(parents=True)
            content = (b"---\ntype: daily\ndate: 2026-10-15\ndaily_schema: 2\n"
                       b"stats: {github: null, slack: null, sessions: null}\n---\n# partial  \n")
            note.write_bytes(content)
            with patch.object(importer, "_verify_pin"):
                ledger = importer.prepare(source, target, root / "output", "261015", SOURCE_COMMIT, "a" * 40, core=core, approved_commit=SOURCE_COMMIT)
            self.assertEqual(ledger["cutover_partial"], {
                "date": "2026-10-15", "path": "Calendar/Daily/26-10/261015.md",
                "sha256": hashlib.sha256(content).hexdigest(),
            })
            self.assertNotIn("261015", [row["date"] for row in ledger["days"]])
            self.assertNotIn("261015", ledger["missing_dates"])
            note.write_bytes(content.replace(b"github: null", b"github: 1"))
            with patch.object(importer, "_verify_pin"), self.assertRaisesRegex(ValueError, "not an uncollected partial"):
                importer.prepare(source, target, root / "other", "261015", SOURCE_COMMIT, "a" * 40, core=core, approved_commit=SOURCE_COMMIT)

    def test_main_rejects_target_not_bound_to_lease_before_writing(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            source, target, bound = root / "source", root / "target", root / "bound"
            for path in (source, target, bound):
                path.mkdir()
            class Core:
                @staticmethod
                @contextlib.contextmanager
                def write_lease(*args, **kwargs):
                    yield type("Lease", (), {"vault": str(bound)})()
            with patch.object(importer.render_daily, "_load_configured_runtime", return_value=(root, Core)):
                with self.assertRaisesRegex(ValueError, "bound to another vault"):
                    importer.main(["--runtime", str(root), "--cutover-date", "261015",
                                   "--source-repo", str(source), "--target-vault", str(target),
                                   "--source-commit", SOURCE_COMMIT])
            self.assertFalse((target / ".gjc").exists())

    def test_prepare_rejects_unapproved_source_commit(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "Unapproved source commit"):
                importer.prepare(root, root, root / "output", "261015", "0" * 40, "a" * 40, core=core,
                                 approved_commit=SOURCE_COMMIT)

    def test_prior_day_is_pinned_and_missing_days_are_not_invented(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            vault, target, output = root / "source", root / "target", root / "output"
            vault.mkdir()
            target.mkdir()
            aliases = target / "Efforts/_aliases.yaml"
            aliases.parent.mkdir()
            aliases.write_text("Alpha:\n  aliases: [repo]\n")
            note = vault / "Daily/26-10/261013.md"
            note.parent.mkdir(parents=True)
            content = ("---\ntype: daily\ndate: 2026-10-13\n"
                       "stats:\n  sessions:\n    count: 1\n    cost: 0.25\n"
                       "    projects: {repo: 1}\n    project_costs: {repo: '0.25'}\n---\n"
                       "# 261013\n\n## TODO\n\n- [ ] Authored  \n\n"
                       "## Summary\n\n### repo\n- Delivered\n")
            note.write_text(content)
            commit_fixture(vault)
            commit_fixture(target)
            with patch.object(importer, "_verify_pin"):
                ledger = importer.prepare(vault, target, output, "261015", SOURCE_COMMIT, "a" * 40, core=core, approved_commit=SOURCE_COMMIT)
            self.assertEqual(note.read_text(), content)
            self.assertEqual(len(ledger["days"]), 1)
            row = ledger["days"][0]
            self.assertEqual(row["date"], "261013")
            self.assertIn("session identities: unavailable", row["exceptions"])
            self.assertIn("261014", ledger["missing_dates"])
            self.assertEqual((output / row["source_path"]).read_bytes(), content.encode())
            self.assertFalse((vault / ".gjc").exists())
            self.assertFalse((target / ".gjc").exists())
            store = importer.day_records.DayRecords(target, root=output)
            self.assertIsNone(store.pointer("261013"))
            frozen = (store.root / "revisions" / (row["revision_sha256"] + ".json")).read_bytes()
            self.assertEqual(importer.day_records.digest(frozen), row["revision_sha256"])
            ledger_path = store.root / "ledger.json"
            ledger_path.write_bytes(importer.day_records._bytes(ledger))
            class Core:
                @staticmethod
                def verify_daily_import_receipt(ledger_path, date, receipt_path, vault):
                    expected = store.root / "import-receipts" / importer.day_records.digest(ledger_path.read_bytes()) / (date + ".json")
                    if receipt_path != expected:
                        raise ValueError("receipt is not issued for ledger")
            receipt_path = store.root / "import-receipts" / importer.day_records.digest(ledger_path.read_bytes()) / "261013.json"
            receipt_path.parent.mkdir(parents=True)
            receipt = {"schema": "daily-import/1", "kind": "daily-import", "date": row["date"],
                       "cutover_date": ledger["cutover_date"], "ledger_sha256": importer.day_records.digest(ledger_path.read_bytes()),
                       "source_path": row["source_path"], "source_sha256": row["source_sha256"],
                       "revision_sha256": row["revision_sha256"], "release": "fixture", "epoch": 1,
                       "target_root": str(target), "original_path": row["original_path"]}
            receipt_path.write_text(json.dumps(receipt))
            forged = json.loads(frozen)
            forged["input_hashes"]["historical_note"] = "0" * 64
            forged_revision = store.freeze(forged)
            forged_ledger = dict(ledger, days=[dict(row, revision_sha256=forged_revision)])
            ledger_path.write_bytes(importer.day_records._bytes(forged_ledger))
            forged_receipt = dict(receipt, revision_sha256=forged_revision,
                                  ledger_sha256=importer.day_records.digest(ledger_path.read_bytes()))
            receipt_path.write_text(json.dumps(forged_receipt))
            with store.locked("261013"), self.assertRaisesRegex(ValueError, "not issued"):
                store.commit_import("261013", forged_revision, receipt_path, ledger_path, core=Core)
            ledger_path.write_bytes(importer.day_records._bytes(ledger))
            receipt_path.write_text(json.dumps(receipt))
            with store.locked("261013"):
                store.commit_import("261013", row["revision_sha256"], receipt_path, ledger_path, core=Core)
            self.assertEqual(store.read("261013")["origin"], "daily-import")
            (output / row["source_path"]).write_text("changed")
            with self.assertRaisesRegex(ValueError, "missing or changed"):
                store.read("261013")

    def test_duplicate_old_paths_refuse_to_guess(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            vault, target, output = root / "source", root / "target", root / "output"
            vault.mkdir()
            target.mkdir()
            (target / "Efforts").mkdir()
            (target / "Efforts/_aliases.yaml").write_text("Alpha: {}\n")
            (vault / "Daily/26-10").mkdir(parents=True)
            for path in (vault / "261013.md", vault / "Daily/26-10/261013.md"):
                path.write_text("same bytes")
            commit_fixture(vault)
            commit_fixture(target)
            with patch.object(importer, "_verify_pin"), self.assertRaisesRegex(ValueError, "Ambiguous"):
                importer.prepare(vault, target, output, "261015", SOURCE_COMMIT, "a" * 40, core=core, approved_commit=SOURCE_COMMIT)

    def test_modified_source_is_not_authenticated_by_head_alone(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            note = source / "261013.md"
            note.write_text("original\n")
            commit_fixture(source)
            note.write_text("changed\n")
            with self.assertRaisesRegex(ValueError, "pinned Git bytes"):
                importer._read_source(source, "261013.md")
