from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "research_writer", ROOT / "oci-gajaeway/ops/research_writer.py"
)
assert SPEC is not None and SPEC.loader is not None
research_writer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = research_writer
SPEC.loader.exec_module(research_writer)


def source_ref(document_id: str, observed_at: str = "2026-12-13T10:00:00Z") -> dict:
    return {
        "document_id": document_id,
        "path": None,
        "locator": {"kind": "native"},
        "file_sha256": None,
        "section_sha256": hashlib.sha256(document_id.encode()).hexdigest(),
        "parser": None,
        "urls": [f"https://t.me/c/123456789/{document_id.rsplit('/', 1)[1]}"],
        "published_at": "2026-12-12T12:00:00Z",
        "observed_at": observed_at,
    }


class Knowledge:
    def __init__(self, root: Path, *, recovery: bool = False):
        self.root = root
        self.release = "test-release"
        self.calls: list[list[str]] = []
        self.documents: dict[str, dict] = {}
        self.recovery = recovery
        self.primary_count = 0
        self.apply_count = 0
        self.recover_count = 0
        self.sync_count = 0

    def inventory(self) -> str:
        files = [{"path": "Atlas/Notes/ai/Models.md"}]
        for relative in self.documents:
            files.append({"path": relative})
        return json.dumps({
            "schema": "knowledge/1",
            "release": self.release,
            "root": str(self.root.resolve()),
            "baseline": "a" * 40,
            "files": files,
        })

    def receipt(self, manifest: dict, *, state: str = "applied") -> dict:
        return {
            "schema": "knowledge/1",
            "release": self.release,
            "run_id": manifest["run_id"],
            "manifest_sha256": "b" * 64,
            "write_state": state,
            "files": [
                {
                    "path": entry["path"],
                    "before_sha256": entry["before_sha256"],
                    "after_sha256": entry["after_sha256"],
                }
                for entry in manifest["files"]
            ],
            "sync": {"state": "not-attempted", "reference": None},
        }

    def __call__(self, arguments: list[str]) -> str:
        self.calls.append(arguments)
        command = arguments[0]
        if command == "primary":
            self.primary_count += 1
            ids_at = arguments.index("--ids") + 1
            topic_at = arguments.index("--source-topic")
            ids = arguments[ids_at:topic_at]
            assert arguments[topic_at + 1] == "general"
            events = [
                {
                    "kind": "observation",
                    "source": "telegram",
                    "document_id": document_id,
                    "source_ref": source_ref(
                        document_id,
                        f"2026-12-13T10:{self.primary_count:02d}:00Z",
                    ),
                }
                for document_id in ids
            ]
            events.append({"kind": "coverage", "source": "telegram", "status": "ok"})
            return json.dumps({
                "schema": "knowledge/1",
                "release": self.release,
                "source": "telegram",
                "source_topic": "general",
                "events": events,
            })
        if command == "inventory":
            return self.inventory()
        if command == "apply":
            self.apply_count += 1
            manifest_path = Path(arguments[arguments.index("--manifest") + 1])
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            journal = Path(arguments[arguments.index("--journal") + 1])
            receipt_path = Path(arguments[arguments.index("--receipt") + 1])
            journal.parent.mkdir(parents=True, exist_ok=True)
            journal.write_text(json.dumps({
                "run_id": manifest["run_id"],
                "writer": "capture",
                "root": manifest["root"],
                "manifest": manifest,
            }), encoding="utf-8")
            if self.recovery and self.apply_count == 1:
                receipt = self.receipt(manifest, state="partial")
                receipt_path.parent.mkdir(parents=True, exist_ok=True)
                receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                return json.dumps({"write_state": "partial"})
            self._write_manifest_files(manifest)
            receipt = self.receipt(manifest)
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            return json.dumps(receipt)
        if command == "recover":
            self.recover_count += 1
            journal = Path(arguments[arguments.index("--journal") + 1])
            document = json.loads(journal.read_text(encoding="utf-8"))
            self._write_manifest_files(document["manifest"])
            receipt_path = research_writer.PENDING / f"{document['run_id']}.json"
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            receipt_path.write_text(json.dumps(self.receipt(document["manifest"])), encoding="utf-8")
            return json.dumps({"write_state": "applied"})
        if command == "sync":
            self.sync_count += 1
            original_path = Path(arguments[arguments.index("--receipt") + 1])
            original = json.loads(original_path.read_text(encoding="utf-8"))
            succeeded = {**original, "sync": {"state": "succeeded", "reference": "c" * 40}}
            sibling = original_path.with_name(original_path.name + ".sync-fixture.json")
            sibling.write_text(json.dumps(succeeded), encoding="utf-8")
            return str(sibling)
        raise AssertionError(f"unexpected knowledge command: {arguments}")

    def _write_manifest_files(self, manifest: dict) -> None:
        for entry in manifest["files"]:
            path = self.root.joinpath(*entry["path"].split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(entry["content"], encoding="utf-8")
            self.documents[entry["path"]] = {"path": entry["path"]}


@pytest.fixture
def writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workspace = tmp_path / "workspace"
    vault = tmp_path / "vault"
    workspace.mkdir()
    (vault / "Atlas/Notes/ai").mkdir(parents=True)
    (vault / "Atlas/Notes/ai/Models.md").write_text("topic", encoding="utf-8")
    for name in ("pending", "synced", "blocked"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(research_writer, "WORKSPACE", workspace)
    monkeypatch.setattr(research_writer, "PENDING", tmp_path / "pending")
    monkeypatch.setattr(research_writer, "SYNCED", tmp_path / "synced")
    monkeypatch.setattr(research_writer, "BLOCKED", tmp_path / "blocked")
    fake = Knowledge(vault)
    monkeypatch.setattr(research_writer, "_knowledge", fake)
    research_writer._LAST_RECEIPTS.clear()
    return fake, vault


def item(msg_id: int, *, title: str | None = None, body: str | None = None) -> dict:
    return {
        "chat_id": "-1001234567890",
        "msg_id": msg_id,
        "title": title or f"연구 노트 {msg_id}",
        "body": body or f"검증된 내용 {msg_id}.",
        "date": "2026-12-13",
        "domain": "ai",
        "topics": ["Atlas/Notes/ai/Models.md"],
    }


def test_save_many_batches_primary_manifest_and_receipt_for_all_items(writer):
    fake, _vault = writer
    items = [item(msg_id) for msg_id in range(13, 0, -1)]

    paths = research_writer.save_many(items)

    assert len(paths) == 13
    assert fake.primary_count == 1
    assert fake.apply_count == 1
    assert fake.sync_count == 1
    primary = next(call for call in fake.calls if call[0] == "primary")
    ids_at = primary.index("--ids") + 1
    topic_at = primary.index("--source-topic")
    assert primary[ids_at:topic_at] == sorted(f"telegram/-1001234567890/{i}" for i in range(1, 14))
    assert primary[topic_at + 1] == "general"
    assert paths == [
        research_writer._capture_path(research_writer._validate_item(value))
        for value in items
    ]
    manifest_call = next(call for call in fake.calls if call[0] == "apply")
    manifest = json.loads(Path(manifest_call[manifest_call.index("--manifest") + 1]).read_text(encoding="utf-8"))
    assert len(manifest["files"]) == 13
    assert all(entry["regions"] == ["capture:create"] for entry in manifest["files"])
    assert all("source_refs: [{" in entry["content"] for entry in manifest["files"])
    receipt = research_writer.receipt_for(paths[0])
    assert receipt["write_state"] == "applied"
    assert receipt["sync"] == {"state": "succeeded", "reference": "c" * 40}
    assert len(receipt["files"]) == 13


def test_repeated_batch_is_idempotent_despite_new_primary_observation_time(writer):
    fake, _vault = writer
    batch = [item(4), item(3)]

    first = research_writer.save_many(batch)
    counts = (fake.apply_count, fake.sync_count)
    second = research_writer.save_many(batch)

    assert second == first
    assert fake.primary_count == 2
    assert (fake.apply_count, fake.sync_count) == counts
    assert research_writer.receipt_for(first[0])["sync"]["state"] == "succeeded"


def test_partial_apply_recovers_from_original_journal_on_retry(writer):
    fake, _vault = writer
    fake.recovery = True
    batch = [item(10), item(11)]

    with pytest.raises(research_writer.ResearchWriterError, match="apply did not reach applied"):
        research_writer.save_many(batch)
    paths = research_writer.save_many(batch)

    assert fake.primary_count == 2
    assert fake.apply_count == 1
    assert fake.recover_count == 1
    assert fake.sync_count == 1
    assert all(research_writer.receipt_for(path)["sync"]["state"] == "succeeded" for path in paths)


def test_missing_primary_observation_fails_before_manifest_or_apply(writer, monkeypatch):
    fake, _vault = writer

    def missing(arguments: list[str]) -> str:
        if arguments[0] == "primary":
            return json.dumps({
                "schema": "knowledge/1",
                "source": "telegram",
                "source_topic": "general",
                "events": [{"kind": "coverage", "source": "telegram", "status": "ok"}],
            })
        return fake(arguments)

    monkeypatch.setattr(research_writer, "_knowledge", missing)
    with pytest.raises(research_writer.ResearchWriterError, match="did not resolve every requested message"):
        research_writer.save_many([item(1)])
    assert fake.apply_count == 0
    assert fake.sync_count == 0


def test_topics_are_vault_relative_atlas_notes_markdown_paths():
    invalid = item(1)
    invalid["topics"] = ["../Notes/ai/Models.md"]
    with pytest.raises(ValueError, match="Atlas/Notes"):
        research_writer.save_many([invalid])


def test_save_is_single_item_wrapper(writer):
    fake, _vault = writer
    value = item(23)
    path = research_writer.save(
        value["chat_id"], value["msg_id"], value["title"], value["body"],
        value["date"], value["domain"], value["topics"],
    )
    assert path.startswith("Atlas/Sources/ai/26-12/261213_telegram_")
    assert fake.primary_count == fake.apply_count == fake.sync_count == 1


def test_dm_report_is_not_a_native_message(writer):
    fake,vault=writer
    report=dict(report_id='a'*64,date='2026-12-13',title='Example',body='Findings',domain='ai',
                topics=['Atlas/Notes/ai/Models.md'],links=['https://example.org/paper'])
    path,=research_writer.save_reports([report])
    text=(vault/path).read_text()
    assert 'origin: research/dm' in text and 'https://example.org/paper' in text
    assert 'telegram/' not in text and fake.primary_count==0
    assert research_writer.save_reports([report])==[path] and fake.sync_count==1
