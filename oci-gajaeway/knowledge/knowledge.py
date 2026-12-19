#!/usr/bin/env python3
"""Installed entrypoint for the guarded knowledge API."""

from __future__ import annotations

import argparse
import contextlib
import copy
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time
import types
from urllib.parse import quote
import uuid
from zoneinfo import ZoneInfo


_REQUIRED_SOURCES = (
    "knowledge.py",
    "vault-pipeline/vault.py",
    "vault-pipeline/compile.py",
    "vault-pipeline/crosswalk.py",
    "research-index/index.py",
    "research-index/primary_sources.py",
    "research-index/search.py",
)
_OPTIONAL_SITE_SOURCES = ("site/vault_export.py", "site/prep_content.py")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_KINDS = frozenset({"note", "attachment", "telegram", "x"})
_TOPICS = frozenset({"crypto", "ai"})
_TELEGRAM_TOPICS = _TOPICS | {"general"}
_X_BINDING_TOPICS = frozenset({"crypto", "ai"})
_PURPOSES = frozenset({"overview", "evidence", "operational"})


class _LauncherFailure(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _UsageFailure(Exception):
    pass


class _SyncFailure(Exception):
    pass


def _profile_setting(key: str) -> object:
    try:
        with open(os.environ["SEOYU_PROFILE"], encoding="utf-8") as stream:
            profile = json.load(stream)
        return profile[key]
    except (KeyError, OSError, json.JSONDecodeError):
        raise _LauncherFailure(f"profile_key_required:{key}") from None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _has_symlink_component(path: str) -> bool:
    absolute = os.path.abspath(path)
    current = os.path.splitdrive(absolute)[0] + os.sep
    for part in Path(absolute).parts[1:]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            return True
    return False


def _read_source(path: str, source_root: str) -> bytes:
    absolute = os.path.abspath(path)
    try:
        if os.path.commonpath((source_root, absolute)) != source_root:
            raise _LauncherFailure("unsafe_source_path")
    except ValueError:
        raise _LauncherFailure("unsafe_source_path") from None
    if _has_symlink_component(source_root) or _has_symlink_component(absolute):
        raise _LauncherFailure("unsafe_source_path")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    descriptor = -1
    try:
        descriptor = os.open(absolute, flags)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise _LauncherFailure("unsafe_source_path")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            return stream.read()
    except _LauncherFailure:
        raise
    except FileNotFoundError:
        raise _LauncherFailure("source_file_missing") from None
    except OSError:
        raise _LauncherFailure("unsafe_source_path") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _bootstrap(
    runtime: str | os.PathLike[str],
) -> tuple[str, str, dict[str, bytes]]:
    try:
        runtime_value = os.fspath(runtime)
    except (TypeError, ValueError):
        raise _LauncherFailure("runtime_path_invalid") from None
    if not isinstance(runtime_value, str) or not os.path.isabs(runtime_value):
        raise _LauncherFailure("runtime_path_invalid")
    runtime_root = os.path.realpath(runtime_value)
    install_path = os.path.join(runtime_root, "install.json")
    if os.path.islink(install_path):
        raise _LauncherFailure("install_document_invalid")
    try:
        with open(install_path, "rb") as stream:
            install = json.load(stream, object_pairs_hook=_unique_object)
    except Exception:
        raise _LauncherFailure("install_document_invalid") from None
    if not isinstance(install, dict):
        raise _LauncherFailure("install_document_invalid")

    source_root_value = install.get("source_root")
    python_value = install.get("python")
    files = install.get("files")
    if (
        not isinstance(source_root_value, str)
        or not os.path.isabs(source_root_value)
        or not isinstance(python_value, str)
        or not os.path.isabs(python_value)
        or not isinstance(files, dict)
    ):
        raise _LauncherFailure("install_document_invalid")
    if (
        not isinstance(sys.executable, str)
        or not os.path.isabs(sys.executable)
        or os.path.abspath(sys.executable) != os.path.abspath(python_value)
    ):
        raise _LauncherFailure("interpreter_mismatch")

    source_root = os.path.abspath(source_root_value)
    if (
        os.path.realpath(source_root) != source_root
        or not os.path.isdir(source_root)
        or _has_symlink_component(source_root)
    ):
        raise _LauncherFailure("unsafe_source_path")

    checked: dict[str, bytes] = {}
    for relative in _REQUIRED_SOURCES:
        expected = files.get(relative)
        if not isinstance(expected, str) or not _SHA256.fullmatch(expected):
            raise _LauncherFailure("source_manifest_incomplete")
        source_path = os.path.abspath(os.path.join(source_root, *relative.split("/")))
        data = _read_source(source_path, source_root)
        if hashlib.sha256(data).hexdigest() != expected:
            raise _LauncherFailure("source_hash_mismatch")
        checked[relative] = data
    for relative in _OPTIONAL_SITE_SOURCES:
        if relative not in files:
            continue
        expected = files[relative]
        if not isinstance(expected, str) or not _SHA256.fullmatch(expected):
            raise _LauncherFailure("source_manifest_incomplete")
        source_path = os.path.abspath(os.path.join(source_root, *relative.split("/")))
        data = _read_source(source_path, source_root)
        if hashlib.sha256(data).hexdigest() != expected:
            raise _LauncherFailure("source_hash_mismatch")
        checked[relative] = data

    try:
        running_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    except OSError:
        raise _LauncherFailure("launcher_source_unavailable") from None
    if running_hash != files["knowledge.py"]:
        raise _LauncherFailure("launcher_source_mismatch")
    return runtime_value, source_root, checked


def _execute_checked(name: str, path: str, source: bytes) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__file__ = path
    module.__package__ = ""
    sys.modules[name] = module
    try:
        code = compile(source, path, "exec", dont_inherit=True)
        exec(code, module.__dict__)
    except Exception:
        sys.modules.pop(name, None)
        raise _LauncherFailure("launcher_module_load_failed") from None
    return module


def _load_checked_modules(
    runtime: str | os.PathLike[str],
    *,
    include_compile: bool = True,
) -> tuple[str, dict[str, types.ModuleType]]:
    runtime_path, source_root, checked = _bootstrap(runtime)

    suffix = uuid.uuid4().hex
    modules = {
        "core": _execute_checked(
            f"_knowledge_core_{suffix}",
            os.path.join(source_root, _REQUIRED_SOURCES[1]),
            checked[_REQUIRED_SOURCES[1]],
        ),
        "primary": _execute_checked(
            f"_knowledge_primary_{suffix}",
            os.path.join(source_root, _REQUIRED_SOURCES[5]),
            checked[_REQUIRED_SOURCES[5]],
        ),
        "index": _execute_checked(
            f"_knowledge_index_{suffix}",
            os.path.join(source_root, _REQUIRED_SOURCES[4]),
            checked[_REQUIRED_SOURCES[4]],
        ),
        "search": _execute_checked(
            f"_knowledge_search_{suffix}",
            os.path.join(source_root, _REQUIRED_SOURCES[6]),
            checked[_REQUIRED_SOURCES[6]],
        ),
        "crosswalk": _execute_checked(
            f"_knowledge_crosswalk_{suffix}",
            os.path.join(source_root, _REQUIRED_SOURCES[3]),
            checked[_REQUIRED_SOURCES[3]],
        ),
    }
    if include_compile:
        modules["compile"] = _execute_checked(
            f"_knowledge_compile_{suffix}",
            os.path.join(source_root, _REQUIRED_SOURCES[2]),
            checked[_REQUIRED_SOURCES[2]],
        )
    modules["core"].__knowledge_source_root__ = source_root
    modules["core"].__knowledge_checked_sources__ = checked
    return runtime_path, modules


def _connect_database(path: str, *, create: bool = False, readonly: bool = False) -> sqlite3.Connection:
    if create and readonly:
        raise _LauncherFailure("index_database_mode_invalid")
    if (
        not os.path.isabs(path)
        or os.path.realpath(path) != path
        or _has_symlink_component(path)
    ):
        raise _LauncherFailure("index_database_path_invalid")
    if not create and not os.path.isfile(path):
        raise _LauncherFailure("index_database_missing")
    mode = "ro" if readonly else "rwc" if create else "rw"
    uri = "file:" + quote(path, safe="/") + f"?mode={mode}"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        if not create and not os.path.isfile(path):
            raise _LauncherFailure("index_database_missing") from None
        raise _LauncherFailure("index_database_unavailable") from None
    connection.row_factory = sqlite3.Row
    return connection


def _parse_limit(value: str) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("invalid limit") from None
    if not 1 <= limit <= 100:
        raise argparse.ArgumentTypeError("invalid limit")
    return limit


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        raise _UsageFailure


def _make_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(prog="knowledge")
    commands = parser.add_subparsers(
        dest="command", required=True, parser_class=_SafeArgumentParser
    )
    search_parser = commands.add_parser("search")
    search_parser.add_argument("purpose")
    search_parser.add_argument("query")
    search_parser.add_argument("--kind")
    search_parser.add_argument("--source-topic", action="append", default=[])
    search_parser.add_argument("--from", dest="source_date_from_inclusive")
    search_parser.add_argument("--to", dest="source_date_until_exclusive")
    search_parser.add_argument("--limit", type=_parse_limit, default=10)
    search_parser.add_argument("--include-history", action="store_true")
    search_parser.add_argument("--json", action="store_true")
    search_parser.add_argument("--staged-validation", action="store_true")
    coverage_parser = commands.add_parser("coverage")
    coverage_parser.add_argument("--json", action="store_true")
    coverage_parser.add_argument("--staged-validation", action="store_true")
    inventory_parser = commands.add_parser("inventory")
    inventory_parser.add_argument("--json", action="store_true", required=True)
    plan_parser = commands.add_parser("plan")
    plan_parser.add_argument("--inventory", required=True)
    plan_parser.add_argument("--json", action="store_true", required=True)
    apply_parser = commands.add_parser("apply")
    apply_parser.add_argument(
        "--writer",
        choices=("capture", "daily", "daily-project", "cleanup", "sync", "migration"),
        required=True,
    )
    apply_parser.add_argument("--manifest", required=True)
    apply_parser.add_argument("--journal", required=True)
    apply_parser.add_argument("--receipt", required=True)
    apply_parser.add_argument("--dry-run", action="store_true")
    crosswalk_stage = commands.add_parser("crosswalk-stage-tree")
    crosswalk_stage.add_argument("--manifest", required=True)
    crosswalk_stage.add_argument("--journal", required=True)
    crosswalk_stage.add_argument("--receipt", required=True)
    crosswalk_rows = commands.add_parser("crosswalk-rows")
    crosswalk_rows.add_argument("--manifest", required=True)
    crosswalk_rows.add_argument("--inverse", action="store_true")
    crosswalk_verify = commands.add_parser("crosswalk-verify")
    crosswalk_verify.add_argument("--manifest", required=True)
    recover_parser = commands.add_parser("recover")
    recover_parser.add_argument("--journal", required=True)
    recover_parser.add_argument(
        "--action", choices=("resume", "rollback"), required=True
    )
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--out", required=True)
    compile_apply_parser = commands.add_parser("compile-apply")
    compile_apply_parser.add_argument("--prepared", required=True)
    compile_apply_parser.add_argument("--answers", required=True)
    compile_apply_parser.add_argument("--receipt", required=True)
    compile_apply_parser.add_argument("--dry-run", action="store_true")
    refresh_parser = commands.add_parser("refresh")
    refresh_parser.add_argument("--json", action="store_true", required=True)
    # installer readiness only: works solely while the release is staged, and the lease cannot write the vault
    refresh_parser.add_argument("--staged-validation", action="store_true")
    sync_parser = commands.add_parser("sync")
    sync_parser.add_argument("--receipt", required=True)
    sync_parser.add_argument("--message")
    commands.add_parser("pull")
    site_export_parser = commands.add_parser("site-export")
    site_export_parser.add_argument("--out", required=True)
    site_prep_parser = commands.add_parser("site-prep")
    site_prep_parser.add_argument("--content", required=True)
    primary_parser = commands.add_parser("primary")
    primary_commands = primary_parser.add_subparsers(
        dest="primary_source", required=True, parser_class=_SafeArgumentParser
    )
    telegram_parser = primary_commands.add_parser("telegram")
    telegram_parser.add_argument("--ids", nargs="+", required=True)
    telegram_parser.add_argument(
        "--source-topic", choices=sorted(_TELEGRAM_TOPICS), required=True
    )
    telegram_parser.add_argument("--json", action="store_true", required=True)
    x_parser = primary_commands.add_parser("x")
    x_parser.add_argument("--files", nargs="+", required=True)
    x_parser.add_argument("--source-topic", choices=sorted(_X_BINDING_TOPICS), required=True)
    x_parser.add_argument("--json", action="store_true", required=True)
    return parser


def _write_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _human_search(result: dict[str, object]) -> None:
    rows = result["results"]
    print(f"{len(rows)} result(s), purpose {result['purpose']}")
    for row in rows:
        title = " ".join(str(row.get("title") or row["id"]).split())
        kind = " ".join(str(row.get("kind") or "unknown").split())
        semantic_type = row.get("type")
        label = f"{title} [{kind}"
        if semantic_type:
            label += f"/{' '.join(str(semantic_type).split())}"
        print(label + "]")
        snippet = row.get("snippet")
        if snippet:
            print(f"  {' '.join(str(snippet).split())}")


def _human_coverage(result: dict[str, object]) -> None:
    counts = result["coverage"]
    keys = ("indexed", "catalogued", "excluded", "failed", "unavailable")
    print("Coverage: " + ", ".join(f"{key} {counts[key]}" for key in keys))


def _failure_code(error: Exception, modules: dict[str, types.ModuleType] | None) -> str:
    if isinstance(error, _LauncherFailure):
        return error.code
    if modules is not None:
        for name, exception_name, code in (
            ("search", "SearchFailure", "search_failed"),
            ("index", "IndexFailure", "index_failed"),
            ("compile", "CompileError", "compile_failed"),
            ("primary", "PrimarySourceError", "primary_source_failed"),
        ):
            exception_type = getattr(modules.get(name), exception_name, None)
            if isinstance(exception_type, type) and isinstance(error, exception_type):
                return code
    return "knowledge_command_failed"


def _check_release_hold(runtime: str, core: types.ModuleType, *, staged_validation: bool = False,
                        crosswalk_release: str | None = None) -> None:
    hold = os.path.join(runtime, "release-hold.json")
    if crosswalk_release is not None and not os.path.lexists(hold):
        raise _LauncherFailure("release_hold_required")
    if os.path.lexists(hold):
        try:
            value = core.read_release_hold(hold)
        except core.KnowledgeError:
            raise _LauncherFailure("release_held")
        allowed = value.get("allow")
        if not ((staged_validation and "installer-stage" in allowed)
                        or (crosswalk_release is not None and "crosswalk" in allowed
                            and value["release_id"] == crosswalk_release)):
            raise _LauncherFailure("release_held")


def _verify_checked_sources(core: types.ModuleType, lease: object, *, staged_validation: bool = False,
                            crosswalk: bool = False) -> None:
    if crosswalk and (lease.writer != "migration" or not lease.maintenance):
        raise _LauncherFailure("migration_lease_required")
    _check_release_hold(lease.runtime, core, staged_validation=staged_validation and lease.maintenance,
                        crosswalk_release=core._runtime_documents(lease.runtime)[0]["crosswalk"]["release_id"] if crosswalk else None)
    source_root = core.__knowledge_source_root__
    if os.path.realpath(lease.source_root) != source_root:
        raise _LauncherFailure("source_root_mismatch")
    for relative, checked_source in core.__knowledge_checked_sources__.items():
        current_source = _read_source(
            os.path.join(source_root, *relative.split("/")), source_root
        )
        if current_source != checked_source:
            raise _LauncherFailure("source_changed_after_check")
    core.require_lease(lease, lease.vault, lease.writer)


def _read_json_input(path: str) -> object:
    absolute = os.path.abspath(path)
    if _has_symlink_component(absolute):
        raise _LauncherFailure("unsafe_input_path")
    try:
        with open(absolute, "r", encoding="utf-8") as stream:
            return json.load(stream, object_pairs_hook=_unique_object)
    except _LauncherFailure:
        raise
    except Exception:
        raise _LauncherFailure("input_document_invalid") from None


def _read_json_object(path: str) -> dict[str, object]:
    value = _read_json_input(path)
    if not isinstance(value, dict):
        raise _LauncherFailure("input_document_invalid")
    return value


def _write_private_json(
    core: types.ModuleType, lease: object, path: str, value: dict[str, object]
) -> None:
    private_path = core._scratch_path(lease, path)
    core._write_json_atomic(private_path, value)


def _lease_sources(lease: object) -> dict[str, object] | None:
    try:
        sources = json.loads(lease.sources_json, object_pairs_hook=_unique_object)
    except Exception:
        raise _LauncherFailure("source_bindings_invalid") from None
    if sources is None:
        return None
    if not isinstance(sources, dict) or set(sources) != {"telegram", "x"}:
        raise _LauncherFailure("source_bindings_invalid")
    return sources


def _validate_telegram_install_binding(
    binding: object, lease: object
) -> tuple[dict[str, object], str]:
    spread_chat_id = _profile_setting("spread_chat_id")
    expected = {"replica_db", "duksua_db", "duksua_chat_id", "admissions_file"}
    if not isinstance(binding, dict) or set(binding) != expected:
        raise _LauncherFailure("telegram_binding_invalid")
    replica_db = binding.get("replica_db")
    if (
        not isinstance(replica_db, str)
        or not os.path.isabs(replica_db)
        or os.path.realpath(replica_db) != replica_db
        or _has_symlink_component(replica_db)
        or binding.get("duksua_db") is not None
        or binding.get("duksua_chat_id") != str(spread_chat_id)
    ):
        raise _LauncherFailure("telegram_binding_invalid")
    expected_admissions = os.path.join(
        lease.project_root, ".gjc", "knowledge", "receipts", "telegram-admissions.json"
    )
    admissions_file = binding.get("admissions_file")
    if (
        not isinstance(admissions_file, str)
        or not os.path.isabs(admissions_file)
        or os.path.abspath(admissions_file) != expected_admissions
        or _has_symlink_component(admissions_file)
    ):
        raise _LauncherFailure("telegram_admissions_path_invalid")
    return binding, admissions_file


def _validate_admissions_document(
    value: object, primary: types.ModuleType
) -> dict[str, object]:
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "by_document_id"}
        or value.get("schema") != "knowledge/1"
        or not isinstance(value.get("by_document_id"), dict)
    ):
        raise _LauncherFailure("telegram_admissions_invalid")
    admissions: dict[str, list[str]] = {}
    for document_id, topics in value["by_document_id"].items():
        if (
            not isinstance(document_id, str)
            or not primary._valid_telegram_document_id(document_id)
            or not isinstance(topics, list)
            or not topics
            or any(
                not isinstance(topic, str) or topic not in _TELEGRAM_TOPICS
                for topic in topics
            )
            or topics != sorted(set(topics))
        ):
            raise _LauncherFailure("telegram_admissions_invalid")
        admissions[document_id] = list(topics)
    return {"schema": "knowledge/1", "by_document_id": admissions}


def _read_telegram_admissions(
    path: str, lease: object, primary: types.ModuleType
) -> dict[str, object]:
    expected = os.path.join(
        lease.project_root, ".gjc", "knowledge", "receipts", "telegram-admissions.json"
    )
    if (
        os.path.abspath(path) != expected
        or _has_symlink_component(path)
        or os.path.islink(path)
    ):
        raise _LauncherFailure("telegram_admissions_path_invalid")
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > 16 * 1024 * 1024
        ):
            raise _LauncherFailure("telegram_admissions_invalid")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            value = json.loads(
                stream.read().decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=primary._reject_json_constant,
            )
    except _LauncherFailure:
        raise
    except Exception:
        raise _LauncherFailure("telegram_admissions_invalid") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return _validate_admissions_document(value, primary)


def _record_telegram_admissions(
    admissions: dict[str, object], ids: list[str], topic: str
) -> dict[str, object]:
    updated = copy.deepcopy(admissions)
    records = updated["by_document_id"]
    for document_id in ids:
        records[document_id] = sorted(set(records.get(document_id, [])) | {topic})
    return updated


def _write_telegram_admissions(
    lease: object,
    core: types.ModuleType,
    primary: types.ModuleType,
    path: str,
    before: dict[str, object],
    after: dict[str, object],
) -> None:
    if before == after:
        return
    if _read_telegram_admissions(path, lease, primary) != before:
        raise _LauncherFailure("telegram_admissions_changed")
    core.require_lease(lease, lease.vault, lease.writer)
    _write_private_json(core, lease, path, after)
    core.require_lease(lease, lease.vault, lease.writer)


class _SnapshotPrimary:
    def __init__(
        self,
        primary: types.ModuleType,
        snapshot: object,
        x_binding: object,
    ) -> None:
        self._primary = primary
        self._snapshot = snapshot
        self._sources = {"telegram": snapshot.sources["telegram"], "x": x_binding}

    def __getattr__(self, name: str) -> object:
        return getattr(self._primary, name)

    def iter_primary_sources(
        self, _sources: object, *, observed_at: str
    ) -> object:
        for event in self._primary.iter_primary_sources(
            self._sources, observed_at=observed_at
        ):
            if (
                isinstance(event, dict)
                and event.get("kind") == "coverage"
                and event.get("source") == "telegram"
            ):
                event = dict(event)
                event["membership_snapshot_sha256"] = (
                    self._snapshot.membership_snapshot_sha256
                )
                event["duksua_db_bound"] = self._sources["telegram"].get("duksua_db") is not None
            yield event


@contextlib.contextmanager
def _primary_snapshot(
    lease: object,
    primary: types.ModuleType,
    *,
    requested_ids: list[str] | None = None,
    topic: str | None = None,
) -> object:
    sources = _lease_sources(lease)
    if sources is None or sources.get("telegram") is None:
        yield {
            "primary": primary,
            "admissions_path": None,
            "admissions_before": None,
            "admissions_after": None,
        }
        return
    binding, admissions_path = _validate_telegram_install_binding(
        sources["telegram"], lease
    )
    admissions_before = _read_telegram_admissions(admissions_path, lease, primary)
    ids = requested_ids or []
    admissions_after = (
        _record_telegram_admissions(admissions_before, ids, topic)
        if ids and topic is not None
        else admissions_before
    )
    try:
        with primary.snapshot_telegram_sources(
            binding,
            admissions=admissions_after,
            cache_root=os.path.join(lease.runtime, "cache", "primary"),
            requested_ids=ids,
            topic=topic if ids else None,
        ) as snapshot:
            yield {
                "primary": _SnapshotPrimary(primary, snapshot, sources.get("x")),
                "snapshot": snapshot,
                "admissions_path": admissions_path,
                "admissions_before": admissions_before,
                "admissions_after": admissions_after,
            }
    except Exception as exc:
        source_error = getattr(primary, "PrimarySourceError", None)
        if isinstance(source_error, type) and isinstance(exc, source_error):
            raise _LauncherFailure(exc.code) from None
        raise


def _observed_at() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalized_primary_observation(
    event: dict[str, object],
    memberships: set[str],
    core: types.ModuleType,
) -> dict[str, object] | None:
    record = event.get("record")
    document_id = event.get("document_id")
    source_ref = event.get("source_ref")
    if (
        not isinstance(record, dict)
        or not isinstance(document_id, str)
        or not isinstance(source_ref, dict)
        or not core._valid_source_ref(source_ref)
        or source_ref.get("document_id") != document_id
    ):
        raise _LauncherFailure("primary_record_invalid")
    normalized = {key: value for key, value in record.items() if key != "text"}
    try:
        normalized_text = json.dumps(
            normalized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        admitted, _reason = core.content_eligibility(normalized_text)
    except Exception:
        raise _LauncherFailure("primary_record_invalid") from None
    if not isinstance(admitted, bool):
        raise _LauncherFailure("primary_record_invalid")
    if not admitted:
        return None

    text = record.get("text")
    if text is not None:
        if not isinstance(text, str):
            raise _LauncherFailure("primary_record_invalid")
        try:
            admitted, _reason = core.content_eligibility(text)
        except Exception:
            raise _LauncherFailure("primary_record_invalid") from None
        if not isinstance(admitted, bool):
            raise _LauncherFailure("primary_record_invalid")
        if not admitted:
            return None

    canonical_url = record.get("canonical_url")
    published_at = record.get("published_at")
    if (canonical_url is not None and not isinstance(canonical_url, str)) or (
        published_at is not None and not isinstance(published_at, str)
    ):
        raise _LauncherFailure("primary_record_invalid")
    result: dict[str, object] = {
        "kind": "observation",
        "document_id": document_id,
        "canonical_url": canonical_url,
        "published_at": published_at,
        "memberships": sorted(memberships),
        "source_ref": source_ref,
    }
    if isinstance(text, str):
        result["text"] = text
    return result


def _primary_command(
    args: argparse.Namespace,
    lease: object,
    core: types.ModuleType,
    primary: types.ModuleType,
) -> dict[str, object]:
    sources = _lease_sources(lease)
    topic = args.source_topic
    observations: list[dict[str, object]] = []
    memberships: dict[str, set[str]] = {}
    coverage: dict[str, object] | None = None

    if args.primary_source == "telegram":
        binding = sources.get("telegram") if isinstance(sources, dict) else None
        if not isinstance(binding, dict):
            raise _LauncherFailure("primary_source_unbound")
        _validate_telegram_install_binding(binding, lease)
        if len(set(args.ids)) != len(args.ids) or any(
            not primary._valid_telegram_document_id(value) for value in args.ids
        ):
            raise _LauncherFailure("primary_ids_invalid")
        requested = set(args.ids)
        for event in primary.iter_primary_sources(sources, observed_at=_observed_at()):
            if not isinstance(event, dict) or event.get("source") != "telegram":
                continue
            kind = event.get("kind")
            document_id = event.get("document_id")
            if kind == "observation" and document_id in requested:
                observations.append(event)
            elif (
                kind == "membership"
                and document_id in requested
                and event.get("topic") in _TELEGRAM_TOPICS
            ):
                memberships.setdefault(document_id, set()).add(event["topic"])
            elif kind == "coverage":
                coverage = event
        if coverage is None or coverage.get("status") != "ok":
            code = coverage.get("code") if isinstance(coverage, dict) else None
            if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
                code = "primary_source_unavailable"
            raise _LauncherFailure(code)
        if {event.get("document_id") for event in observations} != requested:
            raise _LauncherFailure("primary_id_not_bound")
    else:
        x_sources = sources.get("x") if isinstance(sources, dict) else None
        directory = x_sources.get(topic) if isinstance(x_sources, dict) else None
        if not isinstance(directory, str) or not os.path.isabs(directory):
            raise _LauncherFailure("primary_source_unbound")
        root = os.path.abspath(directory)
        requested_files: set[str] = set()
        for value in args.files:
            candidate = os.path.abspath(
                value if os.path.isabs(value) else os.path.join(root, value)
            )
            try:
                within_root = os.path.commonpath((root, candidate)) == root
            except ValueError:
                within_root = False
            if not within_root or candidate == root:
                raise _LauncherFailure("primary_file_outside_binding")
            relative = Path(os.path.relpath(candidate, root)).as_posix()
            if relative in requested_files:
                raise _LauncherFailure("primary_files_invalid")
            requested_files.add(relative)

        containers: set[str] = set()
        selected_ids: set[str] = set()
        for event in primary.iter_primary_sources(sources, observed_at=_observed_at()):
            if (
                not isinstance(event, dict)
                or event.get("source") != "x"
                or (
                    event.get("topic") != topic
                    and event.get("topic_binding") != topic
                )
            ):
                continue
            kind = event.get("kind")
            if kind == "observation":
                container = event.get("container")
                if isinstance(container, str):
                    containers.add(container)
                    if container in requested_files:
                        document_id = event.get("document_id")
                        if isinstance(document_id, str):
                            selected_ids.add(document_id)
                            observations.append(event)
            elif (
                kind == "membership"
                and event.get("document_id") in selected_ids
                and event.get("topic") == topic
            ):
                memberships.setdefault(event["document_id"], set()).add(topic)
            elif kind == "coverage":
                coverage = event
        if coverage is None or coverage.get("status") != "ok":
            raise _LauncherFailure("primary_source_unavailable")
        if not requested_files <= containers:
            raise _LauncherFailure("primary_file_not_bound")

    selected_events: list[dict[str, object]] = []
    for event in observations:
        document_id = event.get("document_id")
        if not isinstance(document_id, str):
            raise _LauncherFailure("primary_record_invalid")
        normalized = _normalized_primary_observation(
            event, memberships.get(document_id, set()), core
        )
        if normalized is None:
            if args.primary_source == "telegram":
                raise _LauncherFailure("primary_content_excluded")
            continue
        selected_events.append(normalized)
    if coverage is not None:
        selected_events.append(coverage)

    return {
        "schema": core.SCHEMA,
        "release": lease.release,
        "source": args.primary_source,
        "source_topic": topic,
        "events": selected_events,
    }


def _sync_git(
    vault: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        ["git", *args], cwd=vault, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    if check and result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise _SyncFailure(f"git {' '.join(args)} failed: {detail}")
    return result


def _sync_git_text(vault: Path, *args: str) -> str:
    return _sync_git(vault, *args).stdout.decode("utf-8").strip()


def _sync_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sync_receipt_path(value: str, lease: object) -> Path:
    path = Path(os.path.abspath(value))
    expected_parent = Path(lease.project_root) / ".gjc/knowledge/receipts/pending"
    if (
        path.parent != expected_parent
        or path.suffix != ".json"
        or _has_symlink_component(str(path))
        or not path.is_file()
    ):
        raise _SyncFailure("receipt path is outside the pending receipt root")
    return path


def _sync_validate_receipt(receipt: dict[str, object], source: Path) -> None:
    run_id = receipt.get("run_id")
    current_sync = receipt.get("sync")
    if (
        receipt.get("schema") != "knowledge/1"
        or not isinstance(receipt.get("release"), str)
        or receipt.get("write_state") != "applied"
        or not isinstance(run_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id)
        or source.name != f"{run_id}.json"
        or not isinstance(receipt.get("manifest_sha256"), str)
        or not _SHA256.fullmatch(receipt["manifest_sha256"])
        or not isinstance(receipt.get("files"), list)
        or not isinstance(current_sync, dict)
    ):
        raise _SyncFailure("receipt is not a valid applied receipt")
    state = current_sync.get("state")
    reference = current_sync.get("reference")
    if state not in {"not-attempted", "pending", "succeeded", "failed"}:
        raise _SyncFailure("receipt sync state is invalid")
    if reference is not None and (
        not isinstance(reference, str) or not re.fullmatch(r"[0-9a-f]{40}", reference)
    ):
        raise _SyncFailure("receipt sync reference is invalid")
    if state == "succeeded" and reference is None:
        raise _SyncFailure("succeeded receipt has no commit reference")


def _sync_latest_receipt(
    source: Path, original: dict[str, object]
) -> tuple[dict[str, object], Path]:
    matches: list[tuple[int, str, dict[str, object]]] = []
    original_body = dict(original)
    original_body.pop("sync", None)
    manifest_sha256 = original.get("manifest_sha256")
    for candidate_path in source.parent.glob(source.name + ".sync-*.json"):
        if _has_symlink_component(str(candidate_path)) or not candidate_path.is_file():
            raise _SyncFailure("sibling receipt is not a regular file")
        try:
            candidate = _read_json_object(str(candidate_path))
        except Exception:
            raise _SyncFailure("sibling receipt is invalid") from None
        if candidate.get("manifest_sha256") != manifest_sha256:
            continue
        candidate_body = dict(candidate)
        candidate_body.pop("sync", None)
        if candidate_body != original_body:
            raise _SyncFailure("sibling receipt does not match the applied receipt")
        sync = candidate.get("sync")
        if not isinstance(sync, dict):
            raise _SyncFailure("sibling receipt sync state is invalid")
        state, reference = sync.get("state"), sync.get("reference")
        if state not in {"pending", "succeeded", "failed"} or (
            reference is not None
            and (
                not isinstance(reference, str)
                or not re.fullmatch(r"[0-9a-f]{40}", reference)
            )
        ):
            raise _SyncFailure("sibling receipt sync state is invalid")
        matches.append((candidate_path.stat().st_mtime_ns, candidate_path.name, candidate))
    if not matches:
        return original, source
    # A succeeded sync is final: it wins over any later or equally dated sibling. Modification times alone are not
    # trustworthy (a runtime restore on 2026-10-23 rewrote them and a stale pending sibling re-ran an old receipt).
    finished = [item for item in matches if item[2]["sync"].get("state") == "succeeded"]
    _modified, name, receipt = max(finished or matches, key=lambda item: (item[0], item[1]))
    return receipt, source.with_name(name)


def _sync_write_receipt(
    source: Path,
    receipt: dict[str, object],
    state: str,
    reference: str | None,
    lease: object,
    core: types.ModuleType,
) -> Path:
    core.require_lease(lease, lease.vault, "sync")
    if _has_symlink_component(str(source.parent)):
        raise _SyncFailure("receipt directory traverses a symlink")
    updated = copy.deepcopy(receipt)
    updated["sync"] = {"state": state, "reference": reference}
    payload = (
        json.dumps(updated, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    for _attempt in range(5):
        target = source.with_name(
            f"{source.name}.sync-{state}-{time.time_ns()}-{uuid.uuid4().hex}.json"
        )
        try:
            descriptor = os.open(
                target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(source.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        core.require_lease(lease, lease.vault, "sync")
        return target
    raise _SyncFailure("could not allocate a sibling sync receipt")


def _sync_relative_path(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\0" in value
        or value.startswith("/")
    ):
        raise _SyncFailure(f"invalid receipt path in {field}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _SyncFailure(f"unsafe receipt path in {field}")
    return value


def _sync_vault_path(root: Path, relative: str) -> Path:
    path = root.joinpath(*relative.split("/"))
    cursor = root
    for part in relative.split("/"):
        cursor /= part
        if cursor.is_symlink():
            raise _SyncFailure("receipt path traverses a symlink")
    return path


def _sync_expected_files(root: Path, receipt: dict[str, object]) -> dict[str, str | None]:
    if receipt.get("write_state") != "applied":
        raise _SyncFailure("receipt write_state is not applied")
    files = receipt.get("files")
    if not isinstance(files, list):
        raise _SyncFailure("receipt files must be a list")
    expected: dict[str, str | None] = {}
    for entry in files:
        if not isinstance(entry, dict):
            raise _SyncFailure("receipt file entry must be an object")
        source = _sync_relative_path(entry.get("path"), "files[].path")
        before, after = entry.get("before_sha256"), entry.get("after_sha256")
        if before is not None and (
            not isinstance(before, str) or not _SHA256.fullmatch(before)
        ):
            raise _SyncFailure("receipt before hash is invalid")
        if after is not None and (
            not isinstance(after, str) or not _SHA256.fullmatch(after)
        ):
            raise _SyncFailure("receipt after hash is invalid")
        moved_to = entry.get("moved_to")
        if moved_to is not None:
            moved_to = _sync_relative_path(moved_to, "files[].moved_to")
            if moved_to == source or after is None or before is None:
                raise _SyncFailure("receipt move is invalid")
            if source in expected or moved_to in expected:
                raise _SyncFailure("receipt contains duplicate paths")
            expected[source] = None
            expected[moved_to] = after
        else:
            if source in expected:
                raise _SyncFailure("receipt contains duplicate paths")
            expected[source] = after

    for relative, digest in expected.items():
        path = _sync_vault_path(root, relative)
        if digest is None:
            if os.path.lexists(path):
                raise _SyncFailure("receipt hash mismatch")
            continue
        if not path.is_file() or _sync_sha256(path.read_bytes()) != digest:
            raise _SyncFailure("receipt hash mismatch")
    return expected


def _sync_parse_z_paths(value: bytes) -> set[bytes]:
    return {entry for entry in value.split(b"\0") if entry}


def _sync_tree_state(vault: Path, revision: str) -> dict[bytes, tuple[str, str]]:
    output = _sync_git(vault, "ls-tree", "-r", "-z", revision).stdout
    state: dict[bytes, tuple[str, str]] = {}
    for record in output.split(b"\0"):
        if not record:
            continue
        metadata, path = record.split(b"\t", 1)
        mode, kind, object_id = metadata.decode("ascii").split(" ")
        if kind != "blob" or mode not in {"100644", "100755"}:
            state[path] = (mode, "")
            continue
        content = _sync_git(vault, "cat-file", "blob", object_id).stdout
        state[path] = (mode, _sync_sha256(content))
    return state


def _sync_index_state(vault: Path) -> dict[bytes, list[tuple[str, str, int]]]:
    output = _sync_git(vault, "ls-files", "--stage", "-z").stdout
    result: dict[bytes, list[tuple[str, str, int]]] = {}
    for record in output.split(b"\0"):
        if not record:
            continue
        metadata, path = record.split(b"\t", 1)
        mode, object_id, stage = metadata.decode("ascii").split(" ")
        result.setdefault(path, []).append((mode, object_id, int(stage)))
    return result


def _sync_staged_paths(vault: Path) -> set[bytes]:
    return _sync_parse_z_paths(
        _sync_git(
            vault, "diff", "--cached", "--name-only", "-z", "--no-renames"
        ).stdout
    )


def _sync_verify_index(
    vault: Path, expected: dict[str, str | None], *, require_all: bool
) -> None:
    head = _sync_tree_state(vault, "HEAD")
    index = _sync_index_state(vault)
    staged = _sync_staged_paths(vault)
    expected_bytes = {os.fsencode(path): digest for path, digest in expected.items()}
    if staged - set(expected_bytes):
        raise _SyncFailure("staged paths are outside the receipt")
    for path in expected_bytes:
        head_entry = head.get(path)
        if head_entry is not None and not head_entry[1]:
            raise _SyncFailure("receipt path is not a regular Git file")
    for path in staged:
        records = index.get(path, [])
        digest = expected_bytes[path]
        if digest is None:
            if records:
                raise _SyncFailure("staged delete still has an index entry")
            continue
        if len(records) != 1 or records[0][2] != 0:
            raise _SyncFailure("staged path has unresolved index stages")
        mode, object_id, _stage = records[0]
        head_entry = head.get(path)
        expected_mode = head_entry[0] if head_entry is not None else "100644"
        if mode != expected_mode:
            raise _SyncFailure("staged file mode does not match HEAD")
        content = _sync_git(vault, "cat-file", "blob", object_id).stdout
        if _sync_sha256(content) != digest:
            raise _SyncFailure("staged bytes do not match the receipt")
    if require_all:
        for path, digest in expected_bytes.items():
            head_entry = head.get(path)
            head_digest = head_entry[1] if head_entry is not None else None
            if head_digest != digest and path not in staged:
                raise _SyncFailure("receipt path was not staged")


def _sync_verify_commit(
    vault: Path, revision: str, expected: dict[str, str | None]
) -> None:
    parent = _sync_git_text(vault, "rev-parse", f"{revision}^")
    parent_tree = _sync_tree_state(vault, parent)
    committed_tree = _sync_tree_state(vault, revision)
    expected_bytes = {os.fsencode(path): digest for path, digest in expected.items()}
    changed = _sync_parse_z_paths(
        _sync_git(
            vault,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "-z",
            "--no-renames",
            parent,
            revision,
        ).stdout
    )
    desired_changes = {
        path
        for path, digest in expected_bytes.items()
        if (parent_tree.get(path)[1] if parent_tree.get(path) else None) != digest
    }
    if changed != desired_changes:
        raise _SyncFailure("commit paths do not exactly match the receipt")
    for path, digest in expected_bytes.items():
        entry = committed_tree.get(path)
        if digest is None:
            if entry is not None:
                raise _SyncFailure("commit did not remove a receipt path")
            continue
        if entry is None or entry[1] != digest:
            raise _SyncFailure("commit bytes do not match the receipt")
        expected_mode = parent_tree[path][0] if path in parent_tree else "100644"
        if entry[0] != expected_mode:
            raise _SyncFailure("commit file mode does not match its parent")


def _sync_worktree_status(vault: Path) -> bytes:
    return _sync_git(
        vault, "status", "--porcelain=v1", "--untracked-files=all"
    ).stdout


def _sync_is_non_fast_forward(output: bytes) -> bool:
    text = output.decode("utf-8", errors="replace").lower()
    return any(
        phrase in text
        for phrase in ("non-fast-forward", "fetch first", "remote contains work")
    )


def _sync_command(
    args: argparse.Namespace,
    lease: object,
    core: types.ModuleType,
) -> int:
    source: Path | None = None
    receipt: dict[str, object] | None = None
    pending_written = False
    commit_sha: str | None = None
    prior_reference: str | None = None
    try:
        source = _sync_receipt_path(args.receipt, lease)
        original = _read_json_object(str(source))
        _sync_validate_receipt(original, source)
        receipt, current_receipt_path = _sync_latest_receipt(source, original)
        _sync_validate_receipt(receipt, source)
        current_sync = receipt["sync"]
        state = current_sync["state"]
        prior_reference = current_sync.get("reference")
        # a finished sync stays finished across releases, so capture-sync can retire it
        if state == "succeeded":
            print(current_receipt_path)
            return 0
        vault = Path(lease.vault)
        if receipt["release"] != lease.release:
            # Only the push of a commit this receipt already made may finish under a later release (a deploy between
            # commit and push orphaned the 10-25 compile); the commit is still verified against the receipt below.
            committed = (
                state in {"failed", "pending"}
                and isinstance(prior_reference, str)
                and prior_reference == _sync_git_text(vault, "rev-parse", "--verify", "HEAD^{commit}")
            )
            if not committed:
                raise _SyncFailure("unsynced receipt belongs to another release")
        _sync_write_receipt(
            source, receipt, "pending", current_sync.get("reference"), lease, core
        )
        pending_written = True
        expected = _sync_expected_files(vault, receipt)

        with contextlib.redirect_stdout(sys.stderr):
            # the committed notes must validate; unrelated notes awaiting owner review do not block the sync
            lint_result = core.lint(
                str(vault),
                paths=[path for path, after in expected.items() if after is not None],
            )
        if lint_result != 0:
            raise _SyncFailure("vault lint rejected the sync")

        repository_root = Path(
            _sync_git_text(vault, "rev-parse", "--show-toplevel")
        ).resolve()
        if repository_root != vault:
            raise _SyncFailure("vault must be the Git repository root")
        branch = _sync_git_text(vault, "symbolic-ref", "--short", "HEAD")
        upstream = f"refs/remotes/origin/{branch}"
        upstream_result = _sync_git(
            vault,
            "rev-parse",
            "--verify",
            "--quiet",
            f"{upstream}^{{commit}}",
            check=False,
        )
        if upstream_result.returncode:
            raise _SyncFailure("missing origin tracking branch")
        upstream_sha = upstream_result.stdout.decode("ascii").strip()
        head_sha = _sync_git_text(vault, "rev-parse", "--verify", "HEAD^{commit}")
        prior_receipt_commit = (
            state in {"failed", "pending"}
            and isinstance(prior_reference, str)
            and prior_reference == head_sha
        )

        expected = _sync_expected_files(vault, receipt)
        head_tree = _sync_tree_state(vault, "HEAD")
        for path, digest in expected.items():
            if digest is None:
                continue
            tracked = head_tree.get(os.fsencode(path))
            if tracked is not None and not tracked[1]:
                raise _SyncFailure("receipt path is not a regular Git file")
            target = _sync_vault_path(vault, path)
            mode = stat.S_IMODE(target.stat().st_mode)
            if bool(mode & 0o111) != (tracked is not None and tracked[0] == "100755"):
                raise _SyncFailure("file mode changed outside the receipt")
        _sync_verify_index(vault, expected, require_all=False)

        ahead = int(_sync_git_text(vault, "rev-list", "--count", f"{upstream}..HEAD"))
        if ahead:
            if not prior_receipt_commit or ahead != 1:
                raise _SyncFailure("local branch has commits not proven by this receipt")
            _sync_verify_commit(vault, head_sha, expected)
            commit_sha = head_sha
        else:
            message = args.message or (
                "research: compile "
                + datetime.now(ZoneInfo("Asia/Seoul")).strftime("%y%m%d-%H%M")
            )
            add_paths: list[str] = []
            for path, digest in expected.items():
                tracked = head_tree.get(os.fsencode(path))
                head_digest = tracked[1] if tracked is not None else None
                if tracked is not None and not tracked[1]:
                    raise _SyncFailure("receipt path is not a regular Git file")
                if head_digest != digest:
                    add_paths.append(f":(top,literal){path}")
            if add_paths:
                _sync_git(vault, "add", "-A", "--", *add_paths)
            expected = _sync_expected_files(vault, receipt)
            _sync_verify_index(vault, expected, require_all=True)
            staged = _sync_git(vault, "diff", "--cached", "--quiet", check=False)
            if staged.returncode == 1:
                _sync_git(
                    vault,
                    "commit",
                    "-q",
                    "-m",
                    message,
                    "--only",
                    "--",
                    *add_paths,
                )
                commit_sha = _sync_git_text(vault, "rev-parse", "HEAD")
                _sync_verify_commit(vault, commit_sha, expected)
            elif staged.returncode != 0:
                raise _SyncFailure("could not inspect the staged index")
            else:
                commit_sha = head_sha

        if commit_sha == head_sha and not ahead:
            succeeded = _sync_write_receipt(
                source, receipt, "succeeded", commit_sha, lease, core
            )
            print(succeeded)
            return 0

        ahead = int(_sync_git_text(vault, "rev-list", "--count", f"{upstream}..HEAD"))
        if ahead != 1:
            raise _SyncFailure("refusing to push commits beyond this receipt")
        _sync_verify_commit(vault, commit_sha, expected)
        _sync_expected_files(vault, receipt)
        _sync_write_receipt(source, receipt, "pending", commit_sha, lease, core)
        pushed = _sync_git(vault, "push", "-q", "origin", branch, check=False)
        if pushed.returncode:
            push_output = pushed.stdout + pushed.stderr
            if not _sync_is_non_fast_forward(push_output):
                raise _SyncFailure("git push failed; no retry attempted")
            if _sync_worktree_status(vault):
                raise _SyncFailure(
                    "non-fast-forward with unrelated working-tree changes"
                )

            old_upstream = upstream_sha
            fetch = _sync_git(
                vault,
                "fetch",
                "-q",
                "origin",
                f"refs/heads/{branch}:{upstream}",
                check=False,
            )
            if fetch.returncode:
                raise _SyncFailure("fetch after non-fast-forward failed")
            new_upstream = _sync_git_text(vault, "rev-parse", upstream)
            if new_upstream == old_upstream:
                raise _SyncFailure("origin did not advance after push rejection")
            ancestry = _sync_git(
                vault,
                "merge-base",
                "--is-ancestor",
                old_upstream,
                new_upstream,
                check=False,
            )
            if ancestry.returncode:
                raise _SyncFailure("origin history changed non-fast-forward")
            remote_changes = _sync_parse_z_paths(
                _sync_git(
                    vault,
                    "diff",
                    "--name-only",
                    "-z",
                    "--no-renames",
                    f"{old_upstream}..{new_upstream}",
                ).stdout
            )
            overlap = remote_changes & {os.fsencode(path) for path in expected}
            if overlap:
                raise _SyncFailure("origin changed receipt paths")
            if _sync_worktree_status(vault):
                raise _SyncFailure("working tree changed after fetch")
            rebased = _sync_git(vault, "rebase", new_upstream, check=False)
            if rebased.returncode:
                _sync_git(vault, "rebase", "--abort", check=False)
                raise _SyncFailure("safe rebase failed and was aborted")
            commit_sha = _sync_git_text(vault, "rev-parse", "HEAD")
            _sync_verify_commit(vault, commit_sha, expected)
            ahead = int(
                _sync_git_text(vault, "rev-list", "--count", f"{upstream}..HEAD")
            )
            if ahead != 1:
                raise _SyncFailure("rebased history is not a single receipt commit")
            _sync_expected_files(vault, receipt)
            _sync_write_receipt(source, receipt, "pending", commit_sha, lease, core)
            pushed = _sync_git(vault, "push", "-q", "origin", branch, check=False)
            if pushed.returncode:
                raise _SyncFailure("push failed after the safe rebase attempt")

        commit_sha = _sync_git_text(vault, "rev-parse", "HEAD")
        succeeded = _sync_write_receipt(
            source, receipt, "succeeded", commit_sha, lease, core
        )
        print(succeeded)
        return 0
    except Exception as error:
        # _SyncFailure reasons are fixed phrases (git failures add git's own stderr); other errors report only their type
        reason = str(error) if isinstance(error, _SyncFailure) else type(error).__name__
        failure_code = f"sync_failed: {reason}"
        if pending_written and source is not None and receipt is not None:
            try:
                failed = _sync_write_receipt(
                    source,
                    receipt,
                    "failed",
                    commit_sha or prior_reference,
                    lease,
                    core,
                )
                print(f"sync receipt: {failed}", file=sys.stderr)
            except Exception:
                failure_code = f"sync_receipt_write_failed: {reason}"
        print(f"knowledge: error: {failure_code}", file=sys.stderr)
        return 2


def _pull_command(lease: object) -> int:
    """Fast-forward the vault from origin under the sync lease (active release only). A dirty, diverged or
    non-fast-forward vault is reported and left untouched; there is no autostash, rebase or force."""
    vault = Path(lease.vault)
    try:
        if _sync_worktree_status(vault):
            raise _SyncFailure("vault has local changes")
        branch = _sync_git_text(vault, "symbolic-ref", "--short", "HEAD")
        pulled = _sync_git(vault, "pull", "--ff-only", "-q", "origin", branch, check=False)
        if pulled.returncode:
            raise _SyncFailure("fast-forward refused")
    except Exception:
        print("knowledge: error: pull_failed", file=sys.stderr)
        return 2
    print(_sync_git_text(vault, "rev-parse", "HEAD"))
    return 0


def _site_sources(lease: object, core: types.ModuleType) -> dict[str, bytes]:
    checked = core.__knowledge_checked_sources__
    if any(relative not in checked for relative in _OPTIONAL_SITE_SOURCES):
        raise _LauncherFailure("site_sources_not_installed")
    return {relative: checked[relative] for relative in _OPTIONAL_SITE_SOURCES}


# The exporter module of this process, with the Core and checked source it was built from.
_SITE_EXPORTER: tuple[types.ModuleType, bytes, types.ModuleType] | None = None


def _site_exporter(lease: object, core: types.ModuleType) -> types.ModuleType:
    global _SITE_EXPORTER
    source = _site_sources(lease, core)["site/vault_export.py"]
    cached = _SITE_EXPORTER
    if cached is not None and cached[0] is core and cached[1] == source:
        return cached[2]
    path = os.path.join(lease.source_root, "site", "vault_export.py")
    exporter = _execute_checked(
        f"_knowledge_site_exporter_{uuid.uuid4().hex}", path, source
    )
    _SITE_EXPORTER = (core, source, exporter)
    return exporter


def _site_prep_source(lease: object, core: types.ModuleType) -> tuple[str, bytes]:
    source = _site_sources(lease, core)["site/prep_content.py"]
    return os.path.join(lease.source_root, "site", "prep_content.py"), source


def _site_content_hashes(content: Path) -> dict[str, str]:
    if not content.is_dir() or content.is_symlink():
        raise _LauncherFailure("site_content_invalid")

    def fail_walk(_error: OSError) -> None:
        raise _LauncherFailure("site_content_invalid")

    result: dict[str, str] = {}
    for directory, directories, files in os.walk(
        content, followlinks=False, onerror=fail_walk
    ):
        directories.sort()
        files.sort()
        for name in directories:
            if (Path(directory) / name).is_symlink():
                raise _LauncherFailure("site_content_invalid")
        for name in files:
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                raise _LauncherFailure("site_content_invalid")
            relative = path.relative_to(content).as_posix()
            if relative == ".export.json":
                continue
            try:
                result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                raise _LauncherFailure("site_content_invalid") from None
    return result


def _site_admitted_inventory_sha256(
    exporter: types.ModuleType,
    core: types.ModuleType,
    index: types.ModuleType,
    lease: object,
) -> str:
    try:
        notes, images, _excluded = exporter._read_vault(
            core, Path(lease.vault)
        )
        projections, _metadata = exporter._project_notes(core, notes, images)
        paths = set(projections) | exporter.published_assets(projections, images)
        inventory = core.inventory(lease.vault)
        rows = inventory.get("files") if isinstance(inventory, dict) else None
        if not isinstance(rows, list):
            raise ValueError("Core inventory is invalid")
        selected = {
            row.get("path"): row
            for row in rows
            if isinstance(row, dict) and row.get("path") in paths
        }
        if set(selected) != paths or any(
            selected[path].get("eligibility") is not True
            or not isinstance(selected[path].get("sha256"), str)
            or not _SHA256.fullmatch(selected[path]["sha256"])
            for path in paths
        ):
            raise ValueError("Core inventory does not match admitted export inputs")
        stamp = index._inventory_stamp(
            {"files": [selected[path] for path in sorted(paths)]}
        )
    except Exception:
        raise _LauncherFailure("site_corpus_fingerprint_failed") from None
    if not isinstance(stamp, str) or not _SHA256.fullmatch(stamp):
        raise _LauncherFailure("site_corpus_fingerprint_failed")
    return stamp


def _site_corpus_sha256(
    input_inventory_sha256: str, export_files: dict[str, str]
) -> str:
    payload = json.dumps(
        {
            "input_inventory_sha256": input_inventory_sha256,
            "export_files": export_files,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _site_validate_receipt(
    metadata: dict[str, object],
    lease: object,
    modules: dict[str, types.ModuleType],
) -> None:
    core = modules["core"]
    expected_policy = _site_policy_sha256(
        modules["index"], core, modules["primary"]
    )
    if (
        metadata.get("schema") != core.SCHEMA
        or metadata.get("release") != lease.release
        or metadata.get("epoch") != lease.epoch
        or metadata.get("manifest_sha256") != lease.manifest_sha256
        or metadata.get("policy_sha256") != expected_policy
    ):
        raise _LauncherFailure("site_export_stale")
    input_inventory_sha256 = metadata.get("input_inventory_sha256")
    export_files = metadata.get("export_files")
    corpus_sha256 = metadata.get("corpus_sha256")
    if (
        not isinstance(input_inventory_sha256, str)
        or not _SHA256.fullmatch(input_inventory_sha256)
        or not isinstance(export_files, dict)
        or not export_files
        or any(
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or "\\" in path
            or "\x00" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or not isinstance(digest, str)
            or not _SHA256.fullmatch(digest)
            for path, digest in export_files.items()
        )
        or not isinstance(corpus_sha256, str)
        or not _SHA256.fullmatch(corpus_sha256)
        or _site_corpus_sha256(input_inventory_sha256, export_files)
        != corpus_sha256
    ):
        raise _LauncherFailure("site_export_stale")


def _site_update_export_hashes(
    content: Path, metadata: dict[str, object]
) -> dict[str, object]:
    updated = dict(metadata)
    updated["export_files"] = _site_content_hashes(content)
    updated["corpus_sha256"] = _site_corpus_sha256(
        updated["input_inventory_sha256"], updated["export_files"]
    )
    return updated


def _site_path(value: str, lease: object) -> Path:
    if not os.path.isabs(value):
        raise _LauncherFailure("site_path_invalid")
    path = Path(os.path.abspath(value))
    try:
        within_project = os.path.commonpath(
            (lease.project_root, str(path))
        ) == lease.project_root
    except ValueError:
        within_project = False
    if (
        not within_project
        or path == Path(lease.project_root)
        or _has_symlink_component(str(path))
    ):
        raise _LauncherFailure("site_path_invalid")
    return path


def _site_policy_sha256(
    index: types.ModuleType,
    core: types.ModuleType,
    primary: types.ModuleType,
) -> str:
    try:
        value = index._policy_sha256(core, primary)
    except Exception:
        raise _LauncherFailure("site_policy_unavailable") from None
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise _LauncherFailure("site_policy_unavailable")
    return value


def _site_export(
    args: argparse.Namespace,
    lease: object,
    modules: dict[str, types.ModuleType],
) -> dict[str, object]:
    core = modules["core"]
    index = modules["index"]
    output = _site_path(args.out, lease)
    exporter = _site_exporter(lease, core)
    # The exporter receives the already authenticated Core module, not a second
    # import from an unchecked filesystem path.
    exporter._load_core = lambda _path: core
    input_inventory_before = _site_admitted_inventory_sha256(
        exporter, core, index, lease
    )
    export_diagnostics = io.StringIO()
    with contextlib.redirect_stderr(export_diagnostics):
        exporter.export(Path(lease.vault), Path(core.__file__), output)
    input_inventory_after = _site_admitted_inventory_sha256(
        exporter, core, index, lease
    )
    if input_inventory_after != input_inventory_before:
        raise _LauncherFailure("site_export_inputs_changed")
    diagnostics = export_diagnostics.getvalue().splitlines()
    receipt_diagnostics = []
    for line in diagnostics:
        reason = line.rpartition(": ")[2]
        if line.startswith("excluded attachment ") and reason in {
            "attachment-content-unadmitted",
            "attachment-not-embedded",
        }:
            receipt_diagnostics.append(
                {"kind": "excluded_attachment", "reason": reason}
            )
        else:
            receipt_diagnostics.append({"kind": "export_diagnostic"})
    metadata = {
        "schema": core.SCHEMA,
        "release": lease.release,
        "epoch": lease.epoch,
        "manifest_sha256": lease.manifest_sha256,
        "policy_sha256": _site_policy_sha256(
            index, core, modules["primary"]
        ),
        "diagnostics": receipt_diagnostics,
        "input_inventory_sha256": input_inventory_after,
        "export_files": {},
    }
    metadata = _site_update_export_hashes(output, metadata)
    core.require_lease(lease, lease.vault, "sync")
    core._write_json_atomic(str(output / ".export.json"), metadata)
    core.require_lease(lease, lease.vault, "sync")
    return {**metadata, "diagnostics": diagnostics}


def _site_prep(
    args: argparse.Namespace,
    lease: object,
    modules: dict[str, types.ModuleType],
) -> dict[str, object]:
    core = modules["core"]
    index = modules["index"]
    content = _site_path(args.content, lease)
    exporter = _site_exporter(lease, core)
    exporter._load_core = lambda _path: core
    _site_sources(lease, core)
    metadata_path = content / ".export.json"
    if _has_symlink_component(str(metadata_path)) or not metadata_path.is_file():
        raise _LauncherFailure("site_export_receipt_missing")
    metadata = _read_json_object(str(metadata_path))
    _site_validate_receipt(metadata, lease, modules)
    if _site_content_hashes(content) != metadata["export_files"]:
        raise _LauncherFailure("site_export_stale")
    current_inventory = _site_admitted_inventory_sha256(
        exporter, core, index, lease
    )
    if current_inventory != metadata["input_inventory_sha256"]:
        raise _LauncherFailure("site_export_stale")

    prep_path, prep_source = _site_prep_source(lease, core)
    previous_argv = sys.argv
    try:
        sys.argv = [prep_path, str(content)]
        with contextlib.redirect_stderr(io.StringIO()):
            _execute_checked(
                f"_knowledge_site_prep_{uuid.uuid4().hex}", prep_path, prep_source
            )
    except Exception:
        raise _LauncherFailure("site_preparation_failed") from None
    finally:
        sys.argv = previous_argv

    current_inventory = _site_admitted_inventory_sha256(
        exporter, core, index, lease
    )
    if current_inventory != metadata["input_inventory_sha256"]:
        raise _LauncherFailure("site_export_stale")
    updated = _site_update_export_hashes(content, metadata)
    core.require_lease(lease, lease.vault, "sync")
    core._write_json_atomic(str(metadata_path), updated)
    core.require_lease(lease, lease.vault, "sync")
    return updated


def main(argv: list[str] | None = None, *, runtime: str | os.PathLike[str]) -> int:
    try:
        args = _make_parser().parse_args(argv)
    except _UsageFailure:
        print("knowledge: error: invalid_arguments", file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code or 0)
    except Exception:
        print("knowledge: error: invalid_arguments", file=sys.stderr)
        return 2

    if args.command == "search":
        if args.purpose not in _PURPOSES:
            print("knowledge: error: purpose_invalid", file=sys.stderr)
            return 2
        if args.kind is not None and args.kind not in _KINDS:
            print("knowledge: error: kind_invalid", file=sys.stderr)
            return 2
        if any(topic not in _TOPICS for topic in args.source_topic):
            print("knowledge: error: source_topics_invalid", file=sys.stderr)
            return 2
    modules: dict[str, types.ModuleType] | None = None
    try:
        crosswalk_held_command = args.command in {"crosswalk-rows", "crosswalk-verify"}
        crosswalk_command = crosswalk_held_command or args.command == "crosswalk-stage-tree"
        anchor = _read_json_object(os.path.join(os.fspath(runtime), "install.json")).get("crosswalk") if crosswalk_command else None
        if crosswalk_command and anchor is None:
            raise _LauncherFailure("no crosswalk anchor installed")
        release = anchor.get("release_id") if crosswalk_held_command and isinstance(anchor, dict) else None
        if crosswalk_held_command and (not isinstance(release, str) or not release):
            raise _LauncherFailure("release_binding_invalid")
        runtime_path, modules = _load_checked_modules(
            runtime, include_compile=args.command in {"prepare", "compile-apply"}
        )
        core = modules["core"]
        _check_release_hold(runtime_path, core,
                            staged_validation=args.command in {"refresh", "search", "coverage"} and args.staged_validation,
                            crosswalk_release=release)
        if args.command in {"search", "coverage", "refresh"}:
            primary = modules["primary"]
            index = modules["index"]
            search = modules["search"]
            with core.write_lease(
                runtime_path, "sync", maintenance=args.staged_validation,
                purpose="installer-stage" if args.staged_validation else None
            ) as lease:
                _verify_checked_sources(core, lease, staged_validation=args.staged_validation)
                with _primary_snapshot(lease, primary) as operation:
                    operation_primary = operation["primary"]
                    connection = _connect_database(
                        lease.db, create=(args.command == "refresh")
                    )
                    try:
                        refresh_result = index.refresh(
                            connection,
                            lease=lease,
                            observed_at=_observed_at(),
                            core=core,
                            primary=operation_primary,
                        )
                        if args.command == "refresh":
                            result = refresh_result
                        elif args.command == "search":
                            result = search.search(
                                connection,
                                lease=lease,
                                core=core,
                                index=index,
                                primary=operation_primary,
                                purpose=args.purpose,
                                query=args.query,
                                kind=args.kind,
                                source_topics=args.source_topic,
                                source_date_from_inclusive=args.source_date_from_inclusive,
                                source_date_until_exclusive=args.source_date_until_exclusive,
                                limit=args.limit,
                                include_history=args.include_history,
                            )
                        else:
                            receipt = index.read_corpus_receipt(
                                connection,
                                lease=lease,
                                core=core,
                                primary=operation_primary,
                            )
                            result = {
                                "schema": core.SCHEMA,
                                "release": lease.release,
                                "corpus_receipt": receipt,
                                "coverage": search._coverage(connection),
                            }
                            core.require_lease(lease, lease.vault, lease.writer)
                    finally:
                        connection.close()
            if args.command == "search" and not args.json:
                _human_search(result)
            elif args.command == "coverage" and not args.json:
                _human_coverage(result)
            else:
                _write_json(result)
        elif args.command == "inventory":
            with core.write_lease(runtime_path, "sync") as lease:
                _verify_checked_sources(core, lease)
                result = dict(core.inventory(lease.vault))
                result["release"] = lease.release
                core.require_lease(lease, lease.vault, lease.writer)
            _write_json(result)
        elif args.command == "plan":
            inventory = _read_json_object(args.inventory)
            with core.write_lease(runtime_path, "sync") as lease:
                _verify_checked_sources(core, lease)
                if inventory.get("release") != lease.release:
                    raise _LauncherFailure("inventory_release_mismatch")
                result = core.plan_migration(lease.vault, inventory)
                core.require_lease(lease, lease.vault, lease.writer)
            _write_json(result)
        elif args.command in {"crosswalk-rows", "crosswalk-verify"}:
            with core.write_lease(runtime_path, "migration", maintenance=True, purpose="crosswalk") as lease:
                _verify_checked_sources(core, lease, crosswalk=True)
                manifest = _read_json_object(args.manifest)
                if manifest.get("kind") != "crosswalk":
                    raise _LauncherFailure("crosswalk_manifest_required")
                if args.command == "crosswalk-rows":
                    result = core.crosswalk_materialize_rows(lease.vault, manifest, lease, inverse=args.inverse)
                else:
                    result = core.verify_crosswalk_published(lease.vault, manifest, lease)
            _write_json(result)
        elif args.command in {"apply", "crosswalk-stage-tree"}:
            writer = "migration" if args.command == "crosswalk-stage-tree" else args.writer
            with core.write_lease(
                runtime_path, writer, maintenance=(writer == "migration")
            ) as lease:
                _verify_checked_sources(core, lease)
                manifest = _read_json_object(args.manifest)
                if args.command == "crosswalk-stage-tree" and manifest.get("kind") != "crosswalk":
                    raise _LauncherFailure("crosswalk_manifest_required")
                result = core.apply_manifest(
                    lease.vault,
                    manifest,
                    args.journal,
                    args.receipt,
                    lease=lease,
                    dry_run=getattr(args, "dry_run", False),
                )
                if getattr(args, "dry_run", False):
                    dry_run_receipt = result.get("write_state") == "blocked" and any(
                        isinstance(conflict, dict)
                        and conflict.get("reason") == "dry-run"
                        for conflict in result.get("conflicts", [])
                    )
                    if not dry_run_receipt:
                        raise _LauncherFailure("apply_failed")
                elif result.get("write_state") != "applied":
                    raise _LauncherFailure("apply_failed")
            _write_json(result)
        elif args.command == "recover":
            _install, release_state = core._runtime_documents(runtime_path)
            phase = release_state.get("phase")
            probe_writer = "migration" if phase in {"blocked", "staged"} else "sync"
            with core.write_lease(
                runtime_path,
                probe_writer,
                maintenance=(probe_writer == "migration"),
            ) as probe_lease:
                _verify_checked_sources(core, probe_lease)
                journal_path = core._scratch_path(probe_lease, args.journal)
                journal = core._read_json(journal_path)
                writer = journal.get("writer") if isinstance(journal, dict) else None
            if writer not in {
                "capture",
                "compiler",
                "daily",
                "daily-project",
                "cleanup",
                "sync",
                "migration",
            }:
                raise _LauncherFailure("recovery_writer_invalid")
            with core.write_lease(
                runtime_path, writer, maintenance=(writer == "migration")
            ) as lease:
                _verify_checked_sources(core, lease)
                result = core.recover(
                    lease.vault, args.journal, args.action, lease=lease
                )
                expected_state = "rolled-back" if args.action == "rollback" else "applied"
                if result.get("write_state") != expected_state:
                    raise _LauncherFailure("recover_failed")
            _write_json(result)
        elif args.command == "prepare":
            compiler = modules["compile"]
            with core.write_lease(runtime_path, "compiler") as lease:
                _verify_checked_sources(core, lease)
                with contextlib.closing(_connect_database(lease.db, readonly=True)) as connection:
                    history_context = {"index": modules["index"], "connection": connection, "lease": lease}
                    result = compiler.prepare(lease.vault, lease, core, history_context=history_context)
                _write_private_json(core, lease, args.out, result)
                core.require_lease(lease, lease.vault, lease.writer)
            _write_json(result)
        elif args.command == "compile-apply":
            compiler = modules["compile"]
            prepared = _read_json_object(args.prepared)
            answers = _read_json_object(args.answers)
            skipped: dict[str, str] = {}
            if not args.dry_run:
                # Record the immutable source snapshot of every answered target first, keyed by the compiler's
                # semantic input_digest, so retrieval can later prove which exact inputs a summary was built from.
                answered = {
                    target.get("path")
                    for target in answers.get("targets", [])
                    if isinstance(target, dict)
                }
                index = modules["index"]
                with core.write_lease(runtime_path, "sync") as lease:
                    _verify_checked_sources(core, lease)
                    with _primary_snapshot(lease, modules["primary"]) as operation:
                        connection = _connect_database(lease.db)
                        try:
                            index._validate_schema(connection)
                            schema_row = connection.execute(
                                "SELECT value FROM metadata WHERE key='schema'"
                            ).fetchone()
                            if (
                                schema_row is None
                                or schema_row[0] != index.INDEX_SCHEMA
                            ):
                                raise index.IndexFailure("index_schema_uninitialized")
                            index.refresh(
                                connection,
                                lease=lease,
                                observed_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                core=core,
                                primary=operation["primary"],
                            )
                            for target in prepared.get("targets", []):
                                if isinstance(target, dict) and target.get("path") in answered and target.get("source_refs"):
                                    # one topic whose sources cannot be snapshotted is left unchanged and reported;
                                    # it no longer blocks every other topic in the batch (2026-11-02)
                                    try:
                                        index.source_snapshot(
                                            connection,
                                            lease=lease,
                                            refs=target["source_refs"],
                                            context={"semantic_input_digest": target.get("input_digest")},
                                            core=core,
                                        )
                                    except index.IndexFailure as failure:
                                        skipped[target["path"]] = str(failure)
                        finally:
                            connection.close()
            with core.write_lease(runtime_path, "compiler") as lease:
                _verify_checked_sources(core, lease)
                receipt_name = os.path.basename(args.receipt)
                journal = (
                    ".gjc/evidence/knowledge/compiler/"
                    + receipt_name
                    + ".journal.json"
                )
                with contextlib.closing(_connect_database(lease.db, readonly=True)) as connection:
                    history_context = {"index": modules["index"], "connection": connection, "lease": lease}
                    result = compiler.apply(
                        lease.vault,
                        lease,
                        core,
                        prepared,
                        answers,
                        journal,
                        args.receipt,
                        dry_run=args.dry_run,
                        skip=set(skipped),
                        history_context=history_context,
                    )
                if skipped:
                    result = {**result, "skipped_targets": skipped}
                dry_run_receipt = args.dry_run and result.get("write_state") == "blocked" and any(
                    isinstance(conflict, dict)
                    and conflict.get("reason") == "dry-run"
                    for conflict in result.get("conflicts", [])
                )
                if result.get("write_state") != "applied" and not dry_run_receipt:
                    raise _LauncherFailure("compile_apply_failed")
            _write_json(result)
        elif args.command == "primary":
            with core.write_lease(runtime_path, "sync") as lease:
                _verify_checked_sources(core, lease)
                requested_ids = (
                    args.ids if args.primary_source == "telegram" else None
                )
                with _primary_snapshot(
                    lease,
                    modules["primary"],
                    requested_ids=requested_ids,
                    topic=args.source_topic if requested_ids else None,
                ) as operation:
                    result = _primary_command(
                        args, lease, core, operation["primary"]
                    )
                    if args.primary_source == "telegram":
                        if operation["admissions_path"] is None:
                            raise _LauncherFailure("primary_source_unbound")
                        _write_telegram_admissions(
                            lease,
                            core,
                            modules["primary"],
                            operation["admissions_path"],
                            operation["admissions_before"],
                            operation["admissions_after"],
                        )
                        connection = _connect_database(lease.db, create=True)
                        try:
                            modules["index"].refresh(
                                connection,
                                lease=lease,
                                observed_at=_observed_at(),
                                core=core,
                                primary=operation["primary"],
                            )
                        finally:
                            connection.close()
                    core.require_lease(lease, lease.vault, lease.writer)
            _write_json(result)
        elif args.command == "sync":
            with core.write_lease(runtime_path, "sync") as lease:
                _verify_checked_sources(core, lease)
                return _sync_command(args, lease, core)
        elif args.command == "pull":
            with core.write_lease(runtime_path, "sync") as lease:
                _verify_checked_sources(core, lease)
                return _pull_command(lease)
        elif args.command in {"site-export", "site-prep"}:
            with core.write_lease(runtime_path, "sync", maintenance=False, purpose=None) as lease:
                _verify_checked_sources(core, lease)
                if args.command == "site-export":
                    result = _site_export(args, lease, modules)
                else:
                    result = _site_prep(args, lease, modules)
                core.require_lease(lease, lease.vault, lease.writer)
            _write_json(result)
        else:
            raise _LauncherFailure("command_invalid")
        return 0
    except Exception as exc:
        print(f"knowledge: error: {_failure_code(exc, modules)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    print(
        "Direct execution is disabled. Use the installed `knowledge` command.",
        file=sys.stderr,
    )
    raise SystemExit(2)
