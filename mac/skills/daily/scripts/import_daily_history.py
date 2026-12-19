#!/usr/bin/env python3
"""Freeze pre-cutover Daily history into private records under a migration lease."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bucket_week
import day_records
import match_projects
import render_daily



def _verify_pin(vault, expected):
    head = subprocess.run(["git", "-C", str(vault), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    if head != expected:
        raise ValueError(f"Frozen vault pin changed: {vault}")


def _read_source(vault, relative):
    cursor = vault
    for part in Path(relative).parts:
        if part in ("", ".", ".."):
            raise ValueError("Invalid frozen source path")
        cursor /= part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Symlink in frozen source: {cursor}")
    content = day_records._read_file(cursor)
    if content is not None:
        pinned = subprocess.run(["git", "-C", str(vault), "show", f"HEAD:{relative}"],
                                capture_output=True)
        if pinned.returncode or pinned.stdout != content:
            raise ValueError(f"Frozen source does not match pinned Git bytes: {relative}")
    return content


def _legacy_sections(body):
    sections = bucket_week.split_sections(body)
    # This translation is confined to the one-time offline import, never runtime lookup.
    return {key: re.sub(r"\[\[Project/([^/\]|]+)/_index(?:\|[^\]]+)?\]\]", r"\1", value)
            for key, value in sections.items()}


def prepare(vault, target, output, cutover, source_commit, target_commit, *, core, approved_commit):
    """Return a source-pinned ledger and frozen revisions; publish no day pointers."""
    vault = Path(vault).resolve(strict=True)
    target = Path(target).resolve(strict=True)
    output = Path(output).absolute()
    if source_commit != approved_commit:
        raise ValueError("Unapproved source commit")
    _verify_pin(vault, source_commit)
    _verify_pin(target, target_commit)
    cutover_date = datetime.strptime("20" + day_records._date(cutover), "%Y%m%d").date()
    partial_path = render_daily.note_path(target, cutover)
    partial_bytes = render_daily._read_canonical_note(target, cutover)
    if partial_bytes is not None and not core.is_partial_current_note(partial_bytes.decode("utf-8"), cutover):
        raise ValueError("Cutover note is not an uncollected partial day")
    cutover_partial = (None if partial_bytes is None else
                       {"date": cutover_date.isoformat(), "path": partial_path.relative_to(target).as_posix(),
                        "sha256": hashlib.sha256(partial_bytes).hexdigest()})
    aliases_path = day_records.ACE_PATHS["aliases"]
    alias_bytes = _read_source(target, aliases_path)
    if alias_bytes is None:
        raise ValueError("Frozen effort aliases are missing")
    alias_index, _canonicals = match_projects.load_index(target / aliases_path)
    unambiguous_aliases = {key: value for key, value in alias_index.items() if value is not None}
    aliases_hash = hashlib.sha256(alias_bytes).hexdigest()
    store = day_records.DayRecords(target, root=output)
    sources_dir = store.root / "sources"
    day_records._check_directory(sources_dir)
    monday = cutover_date - timedelta(days=cutover_date.weekday())
    first = min(cutover_date - timedelta(days=90), monday)
    ledger = {"schema": "daily-import-ledger/1", "cutover_date": cutover,
              "source_root": str(vault), "source_commit": source_commit,
              "target_root": str(target), "target_commit": target_commit,
              "cutover_partial": cutover_partial,
              "days": [], "missing_dates": []}
    for offset in range((cutover_date - first).days):
        current = first + timedelta(days=offset)
        short = current.strftime("%y%m%d")
        candidates = [f"Daily/{current:%y-%m}/{short}.md", f"{short}.md"]
        found = [(relative, content) for relative in candidates
                 if (content := _read_source(vault, relative)) is not None]
        if not found:
            ledger["missing_dates"].append(short)
            continue
        if len(found) != 1:
            raise ValueError(f"Ambiguous frozen Daily source: {short}")
        relative, content = found[0]
        source_hash = hashlib.sha256(content).hexdigest()
        source_copy = sources_dir / (source_hash + ".note")
        day_records._new_file(source_copy, content)
        try:
            metadata, body = bucket_week.parse_frontmatter(content.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise ValueError(f"Frozen Daily source is not UTF-8: {relative}") from error
        if metadata.get("type") not in (None, "daily"):
            raise ValueError(f"Frozen Daily source is not a daily note: {relative}")
        raw_date = metadata.get("date")
        if raw_date is not None and str(raw_date) != current.isoformat():
            raise ValueError(f"Frozen Daily source date disagrees with filename: {relative}")
        sections = _legacy_sections(body)
        summary = bucket_week.parse_summary_section(sections.get("summary", ""), unambiguous_aliases)
        commits, prs = bucket_week.parse_github_section(sections.get("github", ""))
        threads, decisions, channel_counts = bucket_week.parse_slack_section(sections.get("slack", ""))
        stats = metadata.get("stats") if isinstance(metadata.get("stats"), dict) else {}
        coverage = metadata.get("stat_coverage") if isinstance(metadata.get("stat_coverage"), dict) else {}
        exceptions = []
        if raw_date is None:
            exceptions.append("date metadata: unavailable; date from filename")
        if metadata.get("type") is None:
            exceptions.append("type metadata: unavailable")
        for name in ("github", "slack", "sessions"):
            if name not in stats or stats[name] is None:
                exceptions.append(f"{name}: unavailable")
        if "summary" not in sections:
            exceptions.append("outcomes: unavailable")
        exceptions += ["session identities: unavailable", "operations: unavailable"]
        units = set(item.get("repo", "") for item in commits + prs)
        units.update("slack " + channel for channel in channel_counts)
        session_stats = stats.get("sessions")
        if isinstance(session_stats, dict) and isinstance(session_stats.get("projects"), dict):
            units.update("session-aggregate " + key for key in session_stats["projects"])
        matched, pending = {}, []
        for unit in sorted(units - {""}):
            name = unit.removeprefix("slack ").removeprefix("session-aggregate ")
            canonical = match_projects.resolve(name, alias_index)
            if canonical:
                matched[unit] = canonical
            else:
                pending.append(unit)
        record = {"version": 3, "date": short, "origin": "daily-import",
                  "input_hashes": {"historical_note": source_hash, "aliases": aliases_hash},
                  "sources": {"github": {"commits": commits, "pull_requests": prs},
                              "slack": {"threads": threads, "decisions": decisions, "channels": channel_counts},
                              "sessions": stats.get("sessions"), "operations": None},
                  "coverage": {name: coverage.get(name, "unknown") for name in ("github", "slack", "sessions")},
                  "effort_matches": {"project_of": matched, "unclassified": pending},
                  "match_coverage": "historical-aggregate-only",
                  "observation_ids": [], "incidents": [], "outcomes": summary, "knowledge_links": [],
                  "exceptions": exceptions}
        revision = store.freeze(record)
        ledger["days"].append({"date": short, "original_path": relative,
                               "source_path": source_copy.relative_to(output).as_posix(),
                               "source_sha256": source_hash, "revision_sha256": revision,
                               "exceptions": exceptions})
    _verify_pin(vault, source_commit)
    _verify_pin(target, target_commit)
    if render_daily._read_canonical_note(target, cutover) != partial_bytes:
        raise ValueError("Cutover partial note changed during import")
    return ledger


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", required=True, type=Path)
    parser.add_argument("--cutover-date", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--source-repo", required=True, type=Path)
    parser.add_argument("--target-vault", required=True, type=Path)
    args = parser.parse_args(argv)
    _project_root, core = render_daily._load_configured_runtime(args.runtime)
    with core.write_lease(args.runtime, "migration", maintenance=True, purpose="crosswalk") as lease:
        source, target = args.source_repo.resolve(strict=True), args.target_vault.resolve(strict=True)
        if Path(lease.vault).resolve(strict=True) != target.resolve(strict=True):
            raise ValueError("Migration lease is bound to another vault")
        target_commit = core._daily_target_commit(lease)
        directory = target / ".gjc/evidence/daily-import"
        ledger = prepare(source, target, directory, args.cutover_date, args.source_commit, target_commit, core=core,
                         approved_commit=core._daily_source_commit(lease))
        content = day_records._bytes(ledger)
        identity = day_records.digest(content)
        staged_store = day_records.DayRecords(target.resolve(strict=True), root=directory.absolute())
        store = day_records.DayRecords(target.resolve(strict=True))
        ledger_path = directory / "ledger.json"
        day_records._new_file(ledger_path, content)
        core.issue_daily_cutover_authorization(ledger_path, lease)
        for row in ledger["days"]:
            record = staged_store.read_frozen(row["revision_sha256"])
            if store.freeze(record) != row["revision_sha256"]:
                raise ValueError("Imported revision identity changed")
            core.issue_daily_import_receipt(ledger_path, row["date"], lease)
        for row in ledger["days"]:
            receipt_path = store.root / "import-receipts" / identity / (row["date"] + ".json")
            with store.locked(row["date"]):
                store.commit_import(row["date"], row["revision_sha256"], receipt_path, ledger_path, core=core)
        print(json.dumps({"ledger": str(ledger_path), "ledger_sha256": identity,
                          "days": len(ledger["days"]), "missing_dates": ledger["missing_dates"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
