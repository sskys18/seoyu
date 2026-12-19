#!/usr/bin/env python3
"""Initialize and apply one staged Daily project refresh."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid
from zoneinfo import ZoneInfo


CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"
STAGE_SCHEMA = "daily.project-stage.v1"
STAGE_SHA_RE = re.compile(r"[0-9a-f]{40,64}\Z")
ARTIFACTS = frozenset({"stage.json", "manifest.json", "journal.json", "receipt.json"})


def _load_update_index_helpers():
    path = Path(__file__).with_name("update_index.py")
    spec = importlib.util.spec_from_file_location("daily_project_stage_update_index", path)
    if spec is None or spec.loader is None:
        raise ValueError("Daily runtime helpers are unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_UPDATE_INDEX = _load_update_index_helpers()
_configured_roots = _UPDATE_INDEX._configured_roots
_load_core = _UPDATE_INDEX._load_core
_reject_symlink_components = _UPDATE_INDEX._reject_symlink_components


def _is_within(path: Path, parent: Path) -> bool:
    try:
        Path(path).relative_to(Path(parent))
        return True
    except ValueError:
        return False


def _mkdir_checked(path: Path, *, private: bool = False) -> None:
    path = Path(path)
    _reject_symlink_components(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        path.mkdir(mode=0o700)
        info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Staging path component is not a directory: {path}")
    if private:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            os.fchmod(descriptor, 0o700)
        finally:
            os.close(descriptor)


def _write_new_bytes(path: Path, content: bytes) -> None:
    path = Path(path)
    _reject_symlink_components(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(
        path.parent,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _canonical_manifest_hash(manifest: dict) -> str:
    data = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return _sha256(data)


def _json_object_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _absolute_path(value, label: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be an absolute path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must be an absolute path without '..'")
    return Path(os.path.abspath(path))


def _stage_directory(value, vault: Path) -> Path:
    stage_dir = _absolute_path(value, "--stage")
    _reject_symlink_components(stage_dir)
    evidence_root = vault / ".gjc" / "evidence"
    if stage_dir == evidence_root or not _is_within(stage_dir, evidence_root):
        raise ValueError(f"Stage directory must be under {evidence_root}")
    info = stage_dir.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Stage directory is not a directory: {stage_dir}")
    return stage_dir


def _read_stage_metadata(stage_dir: Path, runtime: Path, vault: Path) -> dict:
    stage_json = stage_dir / "stage.json"
    _reject_symlink_components(stage_json)
    info = stage_json.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Stage metadata is not a regular file: {stage_json}")
    try:
        metadata = json.loads(
            stage_json.read_bytes().decode("utf-8"),
            object_pairs_hook=_json_object_without_duplicates,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Invalid stage metadata: {error}") from None
    if not isinstance(metadata, dict) or set(metadata) != {
        "schema", "vault", "runtime", "baseline", "revision"
    }:
        raise ValueError("Stage metadata has an invalid shape")
    if metadata["schema"] != STAGE_SCHEMA:
        raise ValueError("Invalid project stage schema")
    if _absolute_path(metadata["vault"], "stage vault") != vault:
        raise ValueError("Project stage vault does not match configured knowledge.vault")
    if _absolute_path(metadata["runtime"], "stage runtime") != runtime:
        raise ValueError("Project stage runtime does not match configured knowledge.runtime")
    baseline = metadata["baseline"]
    if not isinstance(baseline, str) or not STAGE_SHA_RE.fullmatch(baseline):
        raise ValueError("Project stage baseline must be a Git commit SHA")
    if not isinstance(metadata["revision"], str) or not re.fullmatch(r"[0-9a-f]{64}", metadata["revision"]):
        raise ValueError("Project stage requires a frozen Daily revision")
    return metadata


def _stage_root_entries(stage_dir: Path) -> tuple[Path | None, set[str]]:
    files_dir = None
    artifacts = set()
    for entry in stage_dir.iterdir():
        _reject_symlink_components(entry)
        info = entry.lstat()
        if entry.name == "files":
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Stage files entry must be a directory")
            files_dir = entry
        elif entry.name in ARTIFACTS:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Stage artifact must be a regular file: {entry.name}")
            artifacts.add(entry.name)
        else:
            raise ValueError(f"Staged output outside files/ refused: {entry.name}")
    if "stage.json" not in artifacts:
        raise ValueError("Stage metadata is missing")
    return files_dir, artifacts


def _collect_staged_files(files_dir: Path | None) -> list[tuple[str, Path, bytes, str]]:
    collected = []

    def visit(directory: Path, prefix: Path) -> None:
        for entry in sorted(directory.iterdir(), key=lambda item: item.name):
            _reject_symlink_components(entry)
            info = entry.lstat()
            relative = prefix / entry.name
            if stat.S_ISDIR(info.st_mode):
                visit(entry, relative)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Staged path is not a regular file: {relative}")
            if ".." in relative.parts or "\\" in relative.as_posix():
                raise ValueError(f"Invalid staged relative path: {relative}")
            content = entry.read_bytes()
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError(f"Staged file must be UTF-8: {relative.as_posix()}") from None
            collected.append((relative.as_posix(), entry, content, text))

    if files_dir is not None:
        visit(files_dir, Path())
    return sorted(collected, key=lambda item: item[0])


def _current_file(path: Path) -> tuple[bytes | None, str | None]:
    _reject_symlink_components(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, None
    except NotADirectoryError:
        raise ValueError(f"Vault target parent is not a directory: {path}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Vault target is not a regular file: {path}")
    content = path.read_bytes()
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"Vault target must be UTF-8: {path}") from None
    return content, text


def _manifest_entries(staged_files, vault: Path, core, writer="daily") -> list[dict]:
    entries = []
    for relative, staged_path, after_bytes, after_text in staged_files:
        target = vault / Path(relative)
        before_bytes, before_text = _current_file(target)
        if before_bytes == after_bytes:
            continue
        operation = "create" if before_bytes is None else "patch"
        regions = core._validate_patch(relative, writer, before_text, after_text, operation)
        entries.append({
            "path": relative,
            "operation": operation,
            "regions": regions,
            "before_sha256": None if before_bytes is None else _sha256(before_bytes),
            "after_sha256": _sha256(after_bytes),
            "protected_sha256": (
                None if before_text is None else
                core.protected_digest(relative, before_text, writer)
            ),
            "content": after_text,
        })
    return entries


def _verify_staged_files(staged_files) -> None:
    for relative, staged_path, content, _text in staged_files:
        _reject_symlink_components(staged_path)
        if not stat.S_ISREG(staged_path.lstat().st_mode) or staged_path.read_bytes() != content:
            raise RuntimeError(f"Staged file changed during validation: {relative}")


def _verify_receipt(receipt_path: Path, receipt, manifest: dict, lease, entries: list[dict], core):
    _reject_symlink_components(receipt_path)
    info = receipt_path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("Core receipt is not a regular file")
    try:
        recorded = json.loads(receipt_path.read_bytes().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Core receipt is invalid: {error}") from None
    expected_hash = _canonical_manifest_hash(manifest)
    for value in (receipt, recorded):
        if (not isinstance(value, dict) or value.get("schema") != core.SCHEMA or
                value.get("release") != lease.release or
                value.get("run_id") != manifest["run_id"] or
                value.get("write_state") != "applied" or
                value.get("manifest_sha256") != expected_hash or
                value.get("conflicts") != []):
            raise RuntimeError("Core receipt does not prove the expected applied manifest")
    expected_files = [
        {
            "path": entry["path"],
            "before_sha256": entry["before_sha256"],
            "after_sha256": entry["after_sha256"],
        }
        for entry in entries
    ]
    for value in (receipt, recorded):
        if value.get("files") != expected_files:
            raise RuntimeError("Core receipt file set differs from the staged manifest")


def init_stage(runtime: Path, vault: Path, core, revision: str) -> Path:
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ValueError("A frozen Daily revision is required")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import day_records
    day_records.DayRecords(vault, create=False).read_frozen(revision)
    head = core._git_head(vault)
    if not isinstance(head, str) or not STAGE_SHA_RE.fullmatch(head):
        raise ValueError("Configured vault must have a Git HEAD before project staging")
    day = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%y%m%d")
    evidence_root = vault / ".gjc" / "evidence"
    daily_root = evidence_root / f"daily-{day}"
    for directory in (vault / ".gjc", evidence_root, daily_root):
        _mkdir_checked(directory)
    stage_dir = daily_root / f"project-stage-{uuid.uuid4()}"
    _reject_symlink_components(stage_dir)
    stage_dir.mkdir(mode=0o700)
    _mkdir_checked(stage_dir, private=True)
    files_dir = stage_dir / "files"
    files_dir.mkdir(mode=0o700)
    _mkdir_checked(files_dir, private=True)
    metadata = {
        "schema": STAGE_SCHEMA,
        "vault": str(vault),
        "runtime": str(runtime),
        "baseline": head,
        "revision": revision,
    }
    payload = (json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    _write_new_bytes(stage_dir / "stage.json", payload)
    return stage_dir


def prepare_stage(stage_value, runtime: Path, vault: Path, core, revision: str):
    stage_dir = _stage_directory(stage_value, vault)
    metadata = _read_stage_metadata(stage_dir, runtime, vault)
    if metadata["revision"] != revision:
        raise ValueError("Project stage belongs to another Daily revision")
    current_head = core._git_head(vault)
    if current_head != metadata["baseline"]:
        raise ValueError("Project stage baseline does not match the current vault Git HEAD")

    files_dir, artifacts = _stage_root_entries(stage_dir)
    staged_files = _collect_staged_files(files_dir)
    entries = _manifest_entries(staged_files, vault, core)
    _verify_staged_files(staged_files)
    if artifacts & {"manifest.json", "journal.json", "receipt.json"}:
        raise ValueError("Project stage contains obsolete separate apply artifacts")
    return entries, staged_files, metadata["baseline"]


def apply_committed_stage(stage_value, runtime: Path, vault: Path, core) -> dict:
    """Apply a standalone effort refresh, never a stage for an unapplied day."""
    stage_dir = _stage_directory(stage_value, vault)
    metadata = _read_stage_metadata(stage_dir, runtime, vault)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import day_records
    store = day_records.DayRecords(vault, create=False)
    record = store.read_frozen(metadata["revision"])
    pointer = store.pointer(record["date"])
    if pointer is None or pointer.get("revision") != metadata["revision"] or store.read(record["date"]) != record:
        raise ValueError("Standalone effort stage requires an already committed day")
    if core._git_head(vault) != metadata["baseline"]:
        raise ValueError("Project stage baseline does not match the current vault Git HEAD")
    files_dir, artifacts = _stage_root_entries(stage_dir)
    if artifacts & {"manifest.json", "journal.json", "receipt.json"}:
        raise ValueError("Project stage already contains apply artifacts")
    staged_files = _collect_staged_files(files_dir)
    entries = _manifest_entries(staged_files, vault, core, "daily-project")
    _verify_staged_files(staged_files)
    if not entries:
        return {"receipt": None, "files": []}
    manifest_path, journal_path, receipt_path = (stage_dir / name for name in ("manifest.json", "journal.json", "receipt.json"))
    with core.write_lease(runtime, "daily-project") as lease:
        if os.path.realpath(lease.vault) != os.path.realpath(vault) or core._git_head(vault) != metadata["baseline"]:
            raise ValueError("Project stage binding or baseline changed")
        _verify_staged_files(staged_files)
        manifest = {"schema": core.SCHEMA, "release": lease.release,
                    "run_id": "daily-project-stage-" + uuid.uuid4().hex, "root": lease.vault,
                    "baseline": metadata["baseline"], "writer": "daily-project", "files": entries,
                    "moves": [], "conflicts": []}
        _write_new_bytes(manifest_path, (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode())
        receipt = core.apply_manifest(vault, manifest, journal_path, receipt_path, lease=lease)
        _verify_receipt(receipt_path, receipt, manifest, lease, entries, core)
    return {"receipt": str(receipt_path), "files": [entry["path"] for entry in entries]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init_parser = commands.add_parser("init", help="create a private project stage")
    init_parser.add_argument("--provisional", required=True)
    apply_parser = commands.add_parser("apply-committed", help="apply an effort-only refresh from a committed day")
    apply_parser.add_argument("--stage", required=True)
    args = parser.parse_args(argv)

    try:
        runtime, vault = _configured_roots(CONFIG_PATH)
        _reject_symlink_components(runtime)
        _reject_symlink_components(vault)
        if not runtime.is_dir() or not vault.is_dir():
            raise ValueError("Configured knowledge runtime and vault must be directories")
        core = _load_core(runtime)
        if args.command == "init":
            result = str(init_stage(runtime, vault, core, args.provisional))
            print(result)
        else:
            print(json.dumps(apply_committed_stage(args.stage, runtime, vault, core), ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as error:
        print(f"apply_project_stage: error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
