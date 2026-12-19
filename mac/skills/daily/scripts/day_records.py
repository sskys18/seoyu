#!/usr/bin/env python3
"""Private, content-addressed KST day inputs and receipt-bound pointers."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ace_paths import ACE_PATHS


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{6}", value):
        raise ValueError("date must be YYMMDD")
    datetime.strptime("20" + value, "%Y%m%d")
    return value


def _bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def digest(content):
    return hashlib.sha256(content).hexdigest()


def from_snapshot(snapshot, date):
    """Freeze source-specific inputs without inventing absent coverage or identities."""
    date = _date(date)
    iso = datetime.strptime("20" + date, "%Y%m%d").date().isoformat()
    github = snapshot["github"]
    gh_day = github if github.get("status") == "error" else github["days"][iso]
    sessions = snapshot["sessions"]
    if isinstance(sessions, dict) and isinstance(sessions.get("rows"), list):
        session_day = {**sessions, "rows": [row for row in sessions["rows"] if row["date"] == date]}
    else:
        session_day = sessions if isinstance(sessions, dict) else [row for row in sessions if row["date"] == date]
    sources = {"github": gh_day, "sessions": session_day, "slack": snapshot["slack"][date],
               "operations": snapshot.get("operations", {}).get(date)}
    matches = snapshot.get("matches", {}).get(date)
    summary = snapshot["summaries"][date]
    observation_ids = []
    if isinstance(gh_day, dict):
        for item in gh_day.get("commits", []) + gh_day.get("local_commits", []):
            if item.get("sha"):
                observation_ids.append({"source": "git", "id": item["sha"]})
        for item in gh_day.get("pull_requests", []):
            if item.get("repo") and item.get("number") is not None:
                observation_ids.append({"source": "github-pr", "id": f"{item['repo']}#{item['number']}"})
    incidents = []
    session_rows = session_day.get("rows", []) if isinstance(session_day, dict) else session_day
    if isinstance(session_rows, list):
        for row in session_rows:
            if row.get("session_id") and row.get("source"):
                observation_ids.append({"source": row["source"], "id": row["session_id"], "date": date})
            if row.get("error_count"):
                incidents.append({"session_id": row.get("session_id"), "cause": None,
                                  "resolution": "unknown", "raw_count": row["error_count"]})
    return {"version": 3, "date": date,
            "input_hashes": {name: digest(_bytes(value)) for name, value in sources.items()},
            "sources": sources,
            "coverage": {name: ("unknown" if value is None else
                                  value.get("status", "unknown") if isinstance(value, dict) else "complete")
                         for name, value in sources.items()},
            "effort_matches": matches,
            "match_coverage": "unknown" if matches is None else "supplied",
            "observation_ids": observation_ids,
            "incidents": incidents,
            "outcomes": summary,
            "knowledge_links": snapshot["knowledge_links"]}


def _check_directory(path):
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            current.mkdir(mode=0o700)
            info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Unsafe private evidence directory: {current}")


def _read_file(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Private evidence is not a regular file: {path}")
        return stream.read()


def _new_file(path, content):
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if _read_file(path) != content:
            raise ValueError(f"Immutable private evidence collision: {path}")
        return
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    parent = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


class DayRecords:
    def __init__(self, vault, *, create=True, root=None):
        vault = Path(vault)
        if not vault.is_absolute() or not vault.is_dir() or vault.is_symlink():
            raise ValueError("vault must be an absolute regular directory")
        self.vault = vault
        self.root = Path(root) if root is not None else vault / ".gjc" / "evidence" / "daily-records"
        if not self.root.is_absolute():
            raise ValueError("Daily evidence root must be absolute")
        if create:
            for directory in (self.root / "revisions", self.root / "days", self.root / "locks"):
                _check_directory(directory)

    @contextmanager
    def locked(self, date):
        path = self.root / "locks" / (_date(date) + ".lock")
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "r+b") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Daily lock is not a regular file")
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def freeze(self, record):
        if record.get("version") != 3:
            raise ValueError("Daily input version must be 3")
        _date(record.get("date"))
        content = _bytes(record)
        identity = digest(content)
        _new_file(self.root / "revisions" / (identity + ".json"), content)
        return identity

    def read_frozen(self, revision):
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise ValueError("Invalid frozen Daily revision")
        content = _read_file(self.root / "revisions" / (revision + ".json"))
        if content is None or digest(content) != revision:
            raise ValueError("Frozen Daily revision is missing or changed")
        record = json.loads(content)
        if record.get("version") != 3:
            raise ValueError("Frozen Daily revision has invalid version")
        _date(record.get("date"))
        return record

    def pointer(self, date):
        data = _read_file(self.root / "days" / (_date(date) + ".json"))
        return None if data is None else json.loads(data)

    def read(self, date):
        pointer = self.pointer(date)
        if pointer is None:
            return None
        identity = pointer.get("revision")
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
            raise ValueError("Invalid committed Daily revision")
        content = _read_file(self.root / "revisions" / (identity + ".json"))
        if content is None or digest(content) != identity:
            raise ValueError("Committed Daily revision is missing or changed")
        record = json.loads(content)
        if record.get("date") != date or record.get("version") != 3:
            raise ValueError("Committed Daily revision does not match its pointer")
        receipt_path = pointer.get("receipt_path")
        if not isinstance(receipt_path, str) or not Path(receipt_path).is_absolute():
            raise ValueError("Committed Daily receipt path is missing")
        receipt = _read_file(Path(receipt_path))
        if receipt is None or digest(receipt) != pointer.get("receipt_sha256"):
            raise ValueError("Committed Daily receipt is missing or changed")
        if pointer.get("kind") == "daily-import":
            self._validate_import(date, identity, Path(receipt_path), Path(pointer["ledger_path"]))
        else:
            decoded = json.loads(receipt)
            manifest_path = pointer.get("manifest_path")
            manifest_bytes = _read_file(Path(manifest_path)) if isinstance(manifest_path, str) and Path(manifest_path).is_absolute() else None
            if manifest_bytes is None:
                raise ValueError("Committed Daily manifest is missing")
            manifest = json.loads(manifest_bytes)
            manifest_hash = digest(json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                              separators=(",", ":"), allow_nan=False).encode())
            if (decoded.get("write_state") != "applied" or decoded.get("conflicts") != [] or
                    type(decoded.get("epoch")) not in (int, str) or not decoded.get("epoch") or
                    type(decoded.get("epoch")) is not type(pointer.get("epoch")) or decoded.get("epoch") != pointer.get("epoch") or
                    decoded.get("run_id") != f"daily-{date}-{identity}" or
                    manifest.get("run_id") != decoded.get("run_id") or manifest.get("root") != str(self.vault) or
                    manifest.get("release") != decoded.get("release") or
                    manifest_hash != decoded.get("manifest_sha256") or manifest_hash != pointer.get("manifest_sha256") or
                    decoded.get("files") != [{key: entry.get(key) for key in ("path", "before_sha256", "after_sha256")}
                                             for entry in manifest.get("files", [])]):
                raise ValueError("Committed Daily receipt is not the applied revision")
        return record

    def _validate_import(self, date, revision, receipt_path, ledger_path):
        receipt_bytes, ledger_bytes = _read_file(receipt_path), _read_file(ledger_path)
        if receipt_bytes is None or ledger_bytes is None:
            raise ValueError("Import receipt or ledger is missing")
        receipt, ledger = json.loads(receipt_bytes), json.loads(ledger_bytes)
        issued_path = self.root / "import-receipts" / digest(ledger_bytes) / (date + ".json")
        if (receipt.get("schema") != "daily-import/1" or receipt.get("kind") != "daily-import" or
                receipt.get("date") != date or receipt.get("revision_sha256") != revision or
                receipt.get("ledger_sha256") != digest(ledger_bytes) or
                receipt.get("cutover_date") != ledger.get("cutover_date") or
                _date(date) >= _date(ledger.get("cutover_date")) or
                ledger.get("target_root") != str(self.vault) or receipt.get("target_root") != str(self.vault) or
                receipt_path != issued_path):
            raise ValueError("Import receipt and ledger do not match")
        rows = [row for row in ledger.get("days", []) if row.get("date") == date]
        if (len(rows) != 1 or rows[0].get("revision_sha256") != revision or
                rows[0].get("source_path") != receipt.get("source_path") or
                rows[0].get("source_sha256") != receipt.get("source_sha256") or
                rows[0].get("original_path") != receipt.get("original_path") or
                rows[0].get("original_path") not in (f"{date}.md", f"Daily/{date[:2]}-{date[2:4]}/{date}.md")):
            raise ValueError("Import ledger row does not match receipt")
        revision_bytes = _read_file(self.root / "revisions" / (revision + ".json"))
        if revision_bytes is None or digest(revision_bytes) != revision:
            raise ValueError("Imported Daily revision is missing or changed")
        record = json.loads(revision_bytes)
        if (record.get("version") != 3 or record.get("origin") != "daily-import" or
                record.get("date") != date or
                (record.get("input_hashes") or {}).get("historical_note") != rows[0]["source_sha256"]):
            raise ValueError("Imported Daily revision does not bind its source")
        relative = Path(rows[0]["source_path"])
        expected_root = ledger_path.parent / "sources"
        source = ledger_path.parent / relative
        if relative.is_absolute() or ".." in relative.parts or source.parent != expected_root:
            raise ValueError("Import source is outside private frozen evidence")
        cursor = ledger_path.parent
        for part in relative.parts[:-1]:
            cursor /= part
            info = cursor.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("Unsafe import evidence path")
        content = _read_file(source)
        if content is None or digest(content) != rows[0]["source_sha256"]:
            raise ValueError("Import source is missing or changed")
        return receipt_bytes

    def commit_import(self, date, revision, receipt_path, ledger_path, *, core):
        """Publish a Core-issued import receipt; caller holds the date lock."""
        date = _date(date)
        content = _read_file(self.root / "revisions" / (revision + ".json"))
        if content is None or digest(content) != revision or json.loads(content).get("date") != date:
            raise ValueError("Imported Daily revision is missing or changed")
        core.verify_daily_import_receipt(Path(ledger_path), date, Path(receipt_path), self.vault)
        receipt = self._validate_import(date, revision, Path(receipt_path), Path(ledger_path))
        current = self.pointer(date)
        if current:
            if current.get("revision") == revision and current.get("receipt_sha256") == digest(receipt):
                return current
            raise RuntimeError("Daily import cannot replace an existing pointer")
        pointer = {"version": 3, "kind": "daily-import", "date": date, "revision": revision,
                   "receipt_path": str(Path(receipt_path).absolute()), "receipt_sha256": digest(receipt),
                   "ledger_path": str(Path(ledger_path).absolute()), "previous": None}
        self._publish(date, pointer)
        return pointer

    def commit(self, date, revision, receipt_path, expected_revision, *, manifest_path, core, lease, correction=False):
        """CAS the pointer under locked(date), after validating an applied receipt and both files."""
        core.require_lease(lease, self.vault, "daily")
        date = _date(date)
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise ValueError("Invalid revision digest")
        revision_bytes = _read_file(self.root / "revisions" / (revision + ".json"))
        if revision_bytes is None or digest(revision_bytes) != revision:
            raise ValueError("Frozen Daily revision is missing or changed")
        record = json.loads(revision_bytes)
        if record.get("date") != date or record.get("version") != 3:
            raise ValueError("Frozen Daily revision date does not match")
        receipt_bytes = _read_file(Path(receipt_path))
        if receipt_bytes is None:
            raise ValueError("Applied Daily receipt is missing")
        receipt = json.loads(receipt_bytes)
        current = self.pointer(date)
        if current and current.get("revision") == revision:
            self.read(date)
            if current.get("receipt_sha256") != digest(receipt_bytes):
                raise ValueError("Revision already committed with a different receipt")
            return current
        manifest_bytes = _read_file(Path(manifest_path))
        if manifest_bytes is None:
            raise ValueError("Daily manifest is missing")
        manifest = json.loads(manifest_bytes)
        manifest_hash = digest(json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":"), allow_nan=False).encode())
        if (receipt.get("schema") != core.SCHEMA or manifest.get("schema") != core.SCHEMA or
                receipt.get("release") != lease.release or type(receipt.get("epoch")) is not type(lease.epoch) or
                receipt.get("epoch") != lease.epoch or
                receipt.get("write_state") != "applied" or receipt.get("conflicts") != [] or
                receipt.get("run_id") != f"daily-{date}-{revision}" or
                manifest.get("run_id") != receipt.get("run_id") or
                manifest.get("root") != str(self.vault) or manifest.get("writer") != "daily" or
                not manifest.get("release") or manifest.get("release") != receipt.get("release") or
                receipt.get("manifest_sha256") != manifest_hash or manifest.get("moves") != []):
            raise ValueError("Daily receipt is not applied")
        expected_paths = {f"{ACE_PATHS['daily']}/{date[:2]}-{date[2:4]}/{date}.md",
                          f"{ACE_PATHS['logs']}/{date}.md"}
        files = receipt.get("files")
        if not isinstance(files, list) or any(not isinstance(entry, dict) for entry in files):
            raise ValueError("Daily receipt has invalid files")
        manifest_files = manifest.get("files")
        if not isinstance(manifest_files, list) or any(not isinstance(entry, dict) for entry in manifest_files):
            raise ValueError("Daily manifest has invalid files")
        expected_files = [{key: entry.get(key) for key in ("path", "before_sha256", "after_sha256")}
                          for entry in manifest_files]
        if files != expected_files:
            raise ValueError("Daily receipt file set does not match manifest")
        paths = [entry.get("path") for entry in files]
        if (any(not isinstance(path, str) or not path for path in paths) or
                len(set(paths)) != len(paths) or not expected_paths <= set(paths)):
            raise ValueError("Daily receipt does not bind the note and log")
        for entry in files:
            relative = Path(entry["path"])
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Unsafe Daily artifact path")
            cursor = self.vault
            for component in relative.parts[:-1]:
                cursor /= component
                info = cursor.lstat()
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    raise ValueError("Unsafe Daily artifact path")
            content = _read_file(self.vault / relative)
            if content is None or digest(content) != entry.get("after_sha256"):
                raise ValueError("Daily artifact does not match applied receipt")
        if current:
            self.read(date)
        previous = None if current is None else current.get("revision")
        if previous != expected_revision:
            raise RuntimeError("Daily pointer changed concurrently")
        if previous is not None and not correction:
            raise ValueError("Daily correction must be explicit")
        pointer = {"version": 3, "date": date, "revision": revision,
                   "epoch": receipt["epoch"],
                   "receipt_path": str(Path(receipt_path).absolute()),
                   "receipt_sha256": digest(receipt_bytes), "manifest_path": str(Path(manifest_path).absolute()),
                   "manifest_sha256": manifest_hash, "previous": previous}
        core.require_lease(lease, self.vault, "daily")
        self._publish(date, pointer)
        return pointer

    def _publish(self, date, pointer):
        destination = self.root / "days" / (date + ".json")
        data = _bytes(pointer)
        fd, temporary = tempfile.mkstemp(prefix=".pointer-", dir=destination.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            parent = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
