#!/usr/bin/env python3
"""Evidence-scoped Herdr/Travel tracking. No collectors or completion inference."""
import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path, PurePosixPath

import yaml
from _stage import Stage, add_stage_argument
from ace_paths import ACE_PATHS
from aggregate import hub

PROJECTS = {"herdr": "Herdr", "travel": "Travel"}
VAULT = Path(__file__).resolve().parents[2]
TYPES = ("decision", "troubleshooting", "progress", "session-log")
STATUSES = ("observed", "planned", "in_progress", "blocked", "verified")
START = "<!-- project-tracking:start -->"
END = "<!-- project-tracking:end -->"
SEAL = re.compile(r"\n<!-- project-record-sha256:([0-9a-f]{64}) -->\n\Z")
INDEX_SEAL = re.compile(r"\n<!-- project-tracking-sha256:([0-9a-f]{64}) -->\n<!-- project-tracking:end -->\Z")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}\Z")
HASH = re.compile(r"[0-9a-f]{64}\Z")
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,})\b|"
    r"\bBearer\s+\S+|(?:api[_ -]?key|password|secret|access[_ -]?token)\s*[:=]\s*\S+|"
    r"<\|(?:im_start|im_end|assistant|user|system)\|>|"
    r"(?:^|\n)\s*(?:user|assistant|system)\s*:", re.I
)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    if not isinstance(value, str) or value.lower() not in PROJECTS:
        raise ValueError("project must be Herdr/herdr or Travel/travel")
    return PROJECTS[value.lower()]


def identifier(value, field="id"):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value) or value in (".", ".."):
        raise ValueError(f"invalid {field}")
    return value


def text(value, field, limit=1000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{field} must be nonempty text of at most {limit} characters")
    if any(ord(c) < 32 for c in value) or SECRET.search(value) or "\u2014" in value:
        raise ValueError(f"{field}: secret, transcript, control character or prohibited punctuation")
    return value


def string_list(value, field):
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError(f"{field} must be a list of at most 20 short strings")
    return [text(item, field, 500) for item in value]


def vault_path(vault, relative, *, existing=True):
    """Reject absolute/ambiguous paths, escapes and every symlink component."""
    if not isinstance(relative, str) or "\\" in relative or "\x00" in relative:
        raise ValueError("path must be vault-relative POSIX text")
    parts = PurePosixPath(relative)
    if parts.is_absolute() or not parts.parts or any(p in (".", "..") for p in relative.split("/")):
        raise ValueError("path must be canonical and vault-relative")
    root = Path(vault).resolve(strict=True)
    target = root
    for part in parts.parts:
        target /= part
        if target.is_symlink():
            raise ValueError(f"symlink rejected: {relative}")
    if not target.resolve().is_relative_to(root):
        raise ValueError("path escapes vault")
    if existing and not target.is_file():
        raise ValueError(f"missing evidence file: {relative}")
    if not existing and target.exists() and not target.is_file():
        raise ValueError(f"destination is not a regular file: {relative}")
    return target


def _stage_managed_path(relative):
    return any(relative == f"{ACE_PATHS[key]}/{project}/_index.md" or
               relative.startswith(f"{ACE_PATHS[key]}/{project}/records/") or
               relative.startswith(f"{ACE_PATHS['logs']}/Projects/{project}/records/session-log/")
               for project in PROJECTS.values() for key in ("on", "ongoing", "simmering", "sleeping"))


def hub_relative(vault, project, stage=None):
    root = Path(vault).resolve(strict=True)
    if stage is None:
        class ReadOnlyStage:
            @staticmethod
            def exists(path):
                return path.is_file() and not path.is_symlink()
        stage = ReadOnlyStage()
    path = hub(root, project, stage)
    if path is None:
        raise ValueError(f"Missing effort hub: {project}")
    vault_path(root, path.relative_to(root).as_posix(), existing=False)
    return path.parent.relative_to(root).as_posix()


def record_relative(project, kind, record_id, effort):
    base = f"{ACE_PATHS['logs']}/Projects/{project}" if kind == "session-log" else effort
    return f"{base}/records/{kind}/{record_id}.md"


def _stage_markdown_files(stage, directory):
    files = []
    for child in stage.list_dir(directory):
        try:
            files.extend(_stage_markdown_files(stage, child))
        except ValueError as exc:
            if not str(exc).startswith("Stage directory target is not a directory:"):
                raise
            if child.suffix == ".md":
                files.append(child)
    return sorted(files)


def evidence_files(vault, entries, *, stage=None):
    if not isinstance(entries, list) or not entries or len(entries) > 20:
        raise ValueError("evidence must contain 1..20 path/hash objects")
    result = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise ValueError("evidence entry requires exactly path and sha256")
        if not isinstance(entry["sha256"], str) or not HASH.fullmatch(entry["sha256"]):
            raise ValueError("invalid evidence sha256")
        if entry["path"] in seen:
            raise ValueError("duplicate evidence or hash mismatch")
        if (stage is not None and isinstance(entry["path"], str) and
                _stage_managed_path(entry["path"])):
            path = vault_path(vault, entry["path"], existing=False)
            if not stage.exists(path):
                raise ValueError(f"missing evidence file: {entry['path']}")
            raw = stage.read_text(path).encode("utf-8")
        else:
            path = vault_path(vault, entry["path"])
            raw = path.read_bytes()
        if sha256(raw) != entry["sha256"]:
            raise ValueError("duplicate evidence or hash mismatch")
        seen.add(entry["path"])
        result.append(dict(entry))
    return sorted(result, key=lambda item: item["path"])


def load_json(data):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key: {key}")
            obj[key] = value
        return obj
    return json.loads(data, parse_float=Decimal, object_pairs_hook=unique)


def verified_receipt(vault, entries):
    """Require actual successful receipt and rehash its stdout/stderr, not assertions."""
    for entry in entries:
        raw = vault_path(vault, entry["path"]).read_bytes()
        try:
            receipt = load_json(raw)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(receipt, dict) or receipt.get("schema") != "daily.step.v1":
            continue
        required = {"schema", "run_id", "step", "attempt", "status", "exit_code",
                    "started_at", "finished_at", "command_sha256", "stdout", "stderr"}
        if not required.issubset(receipt):
            raise ValueError("incomplete daily.step.v1 receipt")
        if receipt["status"] != "succeeded" or type(receipt["exit_code"]) is not int or receipt["exit_code"] != 0:
            raise ValueError("verified requires succeeded receipt with exit_code 0")
        identifier(receipt["run_id"], "run_id")
        identifier(receipt["step"], "step")
        if type(receipt["attempt"]) is not int or receipt["attempt"] < 1:
            raise ValueError("invalid receipt attempt")
        expected = f".gjc/evidence/daily-runs/{receipt['run_id']}/{receipt['step']}/attempt-{receipt['attempt']}.json"
        if entry["path"] != expected:
            raise ValueError("receipt is outside its declared run/step/attempt")
        declaration = load_json(vault_path(vault, f".gjc/evidence/daily-runs/{receipt['run_id']}/declaration.json").read_bytes())
        if declaration.get("schema") != "daily.run.v1" or declaration.get("run_id") != receipt["run_id"] or receipt["step"] not in declaration.get("steps", []):
            raise ValueError("receipt does not match a declared execution step")
        if not isinstance(receipt["command_sha256"], str) or not HASH.fullmatch(receipt["command_sha256"]):
            raise ValueError("invalid command hash")
        times = []
        for field in ("started_at", "finished_at"):
            if not isinstance(receipt[field], str):
                raise ValueError("receipt requires finished timestamp")
            timestamp = datetime.fromisoformat(receipt[field].replace("Z", "+00:00"))
            if timestamp.utcoffset() is None:
                raise ValueError("receipt timestamps need timezone")
            times.append(timestamp)
        if times[1] < times[0]:
            raise ValueError("receipt finished before start")
        evidence_files(vault, [receipt["stdout"]])
        evidence_files(vault, [receipt["stderr"]])
        return receipt
    raise ValueError("verified requires daily.step.v1 receipt evidence")


def normalize_record(vault, value, *, session=False, stage=None):
    if not isinstance(value, dict):
        raise ValueError("record must be an object")
    required = {"project", "id", "type", "summary", "status", "goals", "blockers", "next_actions", "evidence"}
    allowed = required | {"date", "stage", "recorded_at"}
    if session:
        allowed |= {"sessions", "cost_estimate", "input_tokens", "output_tokens", "total_tokens", "error_count", "usage_scope"}
    if not required.issubset(value) or set(value) - allowed:
        raise ValueError("missing or unsupported record fields")
    record = {"schema": "project.record.v1", "project": canonical(value["project"]),
              "id": identifier(value["id"]), "type": value["type"], "status": value["status"]}
    if record["type"] not in TYPES or (record["type"] == "session-log" and not session):
        raise ValueError("record type must be decision, troubleshooting or progress")
    if record["status"] not in STATUSES:
        raise ValueError("invalid record status")
    record["summary"] = text(value["summary"], "summary")
    if record["type"] == "progress" and "recorded_at" not in value:
        raise ValueError("progress requires recorded_at for chronological ordering")
    if "recorded_at" in value:
        if not isinstance(value["recorded_at"], str):
            raise ValueError("recorded_at must be a timestamp string")
        stamp = datetime.fromisoformat(value["recorded_at"].replace("Z", "+00:00"))
        if stamp.utcoffset() is None:
            raise ValueError("recorded_at must include timezone")
        record["recorded_at"] = stamp.isoformat()
    for field in ("goals", "blockers", "next_actions"):
        record[field] = string_list(value[field], field)
    if "stage" in value:
        if record["type"] != "progress":
            raise ValueError("stage belongs only to explicit progress records")
        record["stage"] = text(value["stage"], "stage", 150)
    if "date" in value:
        if not isinstance(value["date"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value["date"]):
            raise ValueError("date must be YYYY-MM-DD")
        datetime.strptime(value["date"], "%Y-%m-%d")
        record["date"] = value["date"]
    record["evidence"] = evidence_files(vault, value["evidence"], stage=stage)
    if record["status"] == "verified":
        verified_receipt(vault, record["evidence"])
    if session:
        if record["type"] != "session-log" or record["status"] != "observed":
            raise ValueError("sessions are exclusively observed")
        for field in ("sessions", "cost_estimate", "input_tokens", "output_tokens", "total_tokens", "error_count", "usage_scope"):
            record[field] = value[field]
    return record


def render_record(record, effort):
    """Pure deterministic rendering of an already normalized record."""
    metadata = yaml.safe_dump(record, allow_unicode=True, sort_keys=False, width=10000)
    body = f"---\n{metadata}---\n# {record['type']}: {record['id']}\n\n{record['summary']}\n"
    body += f"\nProject: [[{effort}/_index]]\n"
    for field, heading in (("goals", "Goals"), ("blockers", "Blockers"), ("next_actions", "Next actions")):
        body += f"\n## {heading}\n" + "".join(f"- {item}\n" for item in record[field])
        if not record[field]:
            body += "- unknown\n"
    body += "\n## Evidence\n"
    body += "".join(f"- [[{item['path']}]] (SHA256 `{item['sha256']}`)\n" for item in record["evidence"])
    if record["type"] == "session-log":
        body += "\nNative KST-day usage estimates, not bills or completion evidence. No titles, prompts or raw conversations copied.\n"
    raw = body.encode("utf-8")
    return raw + f"\n<!-- project-record-sha256:{sha256(raw)} -->\n".encode()


def parse_managed(raw, effort):
    content = raw.decode("utf-8")
    match = SEAL.search(content)
    if not match or sha256(content[:match.start()].encode()) != match[1]:
        raise ValueError("user-edited or unmanaged record; refusing overwrite")
    if not content.startswith("---\n") or "\n---\n" not in content[4:]:
        raise ValueError("invalid record frontmatter")
    metadata = yaml.safe_load(content[4:].split("\n---\n", 1)[0])
    if not isinstance(metadata, dict) or metadata.get("schema") != "project.record.v1" or render_record(metadata, effort) != raw:
        raise ValueError("noncanonical managed record")
    return metadata


def reject_source_errors(value):
    if isinstance(value, dict):
        if value.get("status") in ("error", "failed", "unavailable"):
            raise ValueError("snapshot source is unavailable")
        for key, child in value.items():
            if key in ("error", "errors", "source_error", "source_errors") and child:
                raise ValueError("snapshot contains nonempty source error")
            reject_source_errors(child)
    elif isinstance(value, list):
        for child in value:
            reject_source_errors(child)


def integer(value, field):
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a nonnegative integer")
    return value


def decimal_cost(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("cost_estimate must be finite nonnegative decimal")
    try:
        cost = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid cost_estimate") from exc
    if not cost.is_finite() or cost < 0 or len(cost.as_tuple().digits) > 100 or abs(cost.as_tuple().exponent) > 100:
        raise ValueError("cost_estimate out of bounds")
    return cost


def sum_costs(values):
    with localcontext() as ctx:
        ctx.prec = 220 + len(str(len(values)))
        return sum(values, Decimal(0))


def render_sync(snapshot, evidence):
    """Pure snapshot projection to one observed record per native project/KST date."""
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a mapping")
    reject_source_errors(snapshot)
    source = snapshot.get("sessions")
    rows = source.get("rows") if isinstance(source, dict) else source
    if not isinstance(rows, list) or not isinstance(snapshot.get("matches"), dict):
        raise ValueError("snapshot requires session rows and frozen effort matches")
    groups = {}
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("session row must be an object")
        date = row.get("date")
        label = "session " + str(row.get("source", "")) + "/" + str(row.get("session_id", ""))
        day_matches = snapshot["matches"].get(date) or {}
        project = (day_matches.get("project_of") or {}).get(label)
        if not isinstance(project, str) or project.lower() not in PROJECTS:
            continue
        if row.get("usage_scope") != "kst_day" or row.get("source") != "gjc":
            raise ValueError("native session source and usage_scope kst_day required")
        sid = identifier(row.get("session_id"), "session_id")
        if not isinstance(date, str) or not re.fullmatch(r"\d{6}", date):
            raise ValueError("snapshot date must be YYMMDD")
        day = datetime.strptime("20" + date, "%Y%m%d").strftime("%Y-%m-%d")
        if (sid, date) in seen:
            raise ValueError("duplicate (session_id,date)")
        seen.add((sid, date))
        usage = {"session_id": sid, "source": row["source"]}
        for field in ("input_tokens", "output_tokens", "total_tokens", "error_count"):
            usage[field] = integer(row.get(field), field)
        if usage["total_tokens"] != usage["input_tokens"] + usage["output_tokens"]:
            raise ValueError("total_tokens disagrees with input + output")
        usage["cost_estimate"] = format(decimal_cost(row.get("cost_estimate")), "f")
        groups.setdefault((canonical(project), day), []).append(usage)
    records = []
    for (project, day), sessions in sorted(groups.items()):
        sessions.sort(key=lambda item: item["session_id"])
        record = {"project": project, "id": f"sessions-{day}", "type": "session-log", "date": day,
                  "summary": f"Observed {len(sessions)} native session-days on {day}; completion unknown.",
                  "status": "observed", "goals": [], "blockers": [], "next_actions": [],
                  "evidence": [dict(evidence)], "usage_scope": "kst_day", "sessions": sessions,
                  "cost_estimate": format(sum_costs([Decimal(s["cost_estimate"]) for s in sessions]), "f")}
        for field in ("input_tokens", "output_tokens", "total_tokens", "error_count"):
            record[field] = sum(s[field] for s in sessions)
        records.append(record)
    return records


def tracking_section(records, effort):
    """Pure section render. Progress declarations alone supply stage/goals."""
    explicit = sorted((r for r in records if r["type"] == "progress"), key=lambda r: (datetime.fromisoformat(r["recorded_at"]), r["id"]))
    current = explicit[-1] if explicit else {}
    lines = [START, "## Tracking", "", "### 진행",
             f"- 단계: {current.get('stage', 'unknown')}", f"- 상태: {current.get('status', 'unknown')}"]
    lines.append("- 목표:")
    lines.extend(f"  - {item}" for item in current.get("goals", []) or ["unknown"])
    for field, heading in (("blockers", "장애물"), ("next_actions", "다음 행동")):
        lines.extend(["", f"### {heading}"])
        lines.extend(f"- {item}" for item in current.get(field, []) or ["unknown"])
    lines.extend(["", "### Records"])
    for kind in TYPES:
        lines.append(f"- {kind}: `records/{kind}/`")
        for record in sorted((r for r in records if r["type"] == kind), key=lambda r: r["id"]):
            target = record_relative(record["project"], kind, record["id"], effort).removesuffix(".md")
            lines.append(f"  - [[{target}|{record['id']}]] ({record['status']})")
    lines.extend(["", "세션 관측은 완료가 아님. 단계와 목표는 명시적 progress 기록에만 근거함."])
    payload = "\n".join(lines) + "\n"
    return payload + f"<!-- project-tracking-sha256:{sha256(payload.encode())} -->\n" + END


def render_batch(vault, values, *, session=False, stage):
    """Read/validate full batch and return a write plan; no filesystem mutations."""
    if not isinstance(values, list) or not values or len(values) > 1000:
        raise ValueError("batch must contain 1..1000 records")
    records = [normalize_record(vault, value, session=session, stage=stage) for value in values]
    guards = {}
    writes = {}
    all_records = {}
    incoming = set()
    for record in records:
        key = (record["project"], record["id"])
        if key in incoming:
            raise ValueError("duplicate project record ID")
        incoming.add(key)
    inventories = {}
    hubs = {}
    for project in sorted({r["project"] for r in records}):
        effort = hub_relative(vault, project, stage)
        hubs[project] = effort
        folders = [Path(vault).resolve() / effort / "records",
                   Path(vault).resolve() / ACE_PATHS["logs"] / "Projects" / project / "records" / "session-log"]
        paths = sorted(path for folder in folders for path in _stage_markdown_files(stage, folder))
        inventories[project] = [str(p.relative_to(Path(vault).resolve())) for p in paths]
        existing = {}
        for path in paths:
            relative = str(path.relative_to(Path(vault).resolve()))
            checked = vault_path(vault, relative, existing=False)
            raw = stage.read_text(checked).encode("utf-8")
            metadata = parse_managed(raw, effort)
            value = {k: v for k, v in metadata.items() if k != "schema"}
            normalize_record(vault, value, session=metadata["type"] == "session-log", stage=stage)
            expected = record_relative(project, metadata["type"], metadata["id"], effort)
            if metadata["project"] != project or expected != relative or metadata["id"] in existing:
                raise ValueError("conflicting managed record ID/path")
            guards[relative] = sha256(raw)
            existing[metadata["id"]] = metadata
        all_records[project] = existing
    for record in records:
        project = record["project"]
        relative = record_relative(project, record["type"], record["id"], hubs[project])
        target = vault_path(vault, relative, existing=False)
        raw = render_record(record, hubs[project])
        prior = all_records[project].get(record["id"])
        if prior is not None and render_record(prior, hubs[project]) != raw:
            old_claims = {key: value for key, value in prior.items() if key != "evidence"}
            new_claims = {key: value for key, value in record.items() if key != "evidence"}
            if record["type"] != "session-log" or old_claims != new_claims:
                raise ValueError(f"conflicting immutable ID: {project}/{record['id']}")
            record = prior
        if prior is None:
            if stage.exists(target):
                raise ValueError("unmanaged destination exists")
            guards[relative] = None
            writes[relative] = raw
        all_records[project][record["id"]] = record
    for project, known in all_records.items():
        relative = f"{hubs[project]}/_index.md"
        index_path = vault_path(vault, relative, existing=False)
        if not stage.exists(index_path):
            raise ValueError(f"missing evidence file: {relative}")
        raw = stage.read_text(index_path).encode("utf-8")
        content = raw.decode("utf-8")
        if content.count(START) != 1 or content.count(END) != 1 or content.index(END) < content.index(START):
            raise ValueError("index requires one ordered marker-owned tracking section")
        begin, end = content.index(START), content.index(END) + len(END)
        segment = content[begin:end]
        seal = INDEX_SEAL.search(segment)
        if not seal or sha256(segment[:seal.start() + 1].encode()) != seal[1]:
            raise ValueError("user-edited or unsealed tracking section; refusing overwrite")
        updated = (content[:begin] + tracking_section(list(known.values()), hubs[project]) + content[end:]).encode()
        guards[relative] = sha256(raw)
        if updated != raw:
            writes[relative] = updated
    # Guard referenced receipts and their output hashes through the write boundary too.
    for known in all_records.values():
        for record in known.values():
            refs = list(record["evidence"])
            if record["status"] == "verified":
                receipt = verified_receipt(vault, refs)
                refs += [receipt["stdout"], receipt["stderr"]]
            for entry in refs:
                if entry["path"] in writes:
                    raise ValueError("evidence cannot reference a destination in this batch")
                guards[entry["path"]] = entry["sha256"]
    return {"writes": writes, "guards": guards, "inventories": inventories, "hubs": hubs,
            "records": len(records), "projects": sorted(all_records)}


def check_guards(vault, plan, stage):
    for relative, expected in plan["guards"].items():
        path = vault_path(vault, relative, existing=False)
        if _stage_managed_path(relative):
            raw = stage.read_text(path).encode("utf-8") if stage.exists(path) else None
        else:
            raw = path.read_bytes() if path.is_file() else None
        actual = sha256(raw) if raw is not None else None
        if actual != expected:
            raise ValueError(f"optimistic guard changed: {relative}")
    for project, expected in plan["inventories"].items():
        effort = hub_relative(vault, project, stage)
        if effort != plan["hubs"][project]:
            raise ValueError("Effort hub changed during planning")
        folders = [Path(vault).resolve() / effort / "records",
                   Path(vault).resolve() / ACE_PATHS["logs"] / "Projects" / project / "records" / "session-log"]
        actual = [str(path.relative_to(Path(vault).resolve())) for path in sorted(
                  path for folder in folders for path in _stage_markdown_files(stage, folder))]
        if actual != expected:
            raise ValueError("record inventory changed during planning")


def apply_batch(vault, plan, stage):
    """Optimistically guarded writes into the shared project stage."""
    check_guards(vault, plan, stage)
    for relative in sorted(plan["writes"]):
        target = vault_path(vault, relative, existing=False)
        raw = stage.read_text(target).encode("utf-8") if stage.exists(target) else None
        actual = sha256(raw) if raw is not None else None
        if actual != plan["guards"][relative]:
            raise ValueError(f"optimistic destination changed: {relative}")
    for relative, raw in sorted(plan["writes"].items()):
        stage.write_text(vault_path(vault, relative, existing=False), raw.decode("utf-8"))
    return {"records": plan["records"], "projects": plan["projects"],
            "written": sorted(plan["writes"]), "unchanged": not bool(plan["writes"])}


def recall(vault, project, kind, query):
    project = canonical(project)
    if kind not in TYPES:
        raise ValueError("unsupported record type")
    terms = text(query, "query", 300).casefold().split()
    effort = hub_relative(vault, project)
    vault_path(vault, f"{effort}/_index.md")
    folder = vault_path(vault, record_relative(project, kind, ".probe", effort), existing=False).parent
    if folder.exists() and not folder.is_dir():
        raise ValueError("record folder is not a directory")
    matches = []
    for path in sorted(folder.glob("*.md")) if folder.exists() else []:
        relative = path.relative_to(Path(vault).resolve()).as_posix()
        raw = vault_path(vault, relative).read_bytes()
        record = parse_managed(raw, effort)
        normalize_record(vault, {key: value for key, value in record.items() if key != "schema"}, session=kind == "session-log")
        expected = record_relative(project, kind, record["id"], effort)
        if record["project"] != project or record["type"] != kind or relative != expected:
            raise ValueError("record type or path identity mismatch")
        searchable = " ".join([record["id"], record["summary"], record.get("stage", ""), *record["goals"], *record["blockers"], *record["next_actions"]]).casefold()
        if all(term in searchable for term in terms):
            matches.append({"path": relative, "sha256": sha256(raw), "type": kind,
                            "status": record["status"], "summary": record["summary"],
                            "evidence": record["evidence"]})
    return {"project": project, "type": kind, "query": query, "matches": matches}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sync = commands.add_parser("sync")
    sync.add_argument("--snapshot", required=True, help="existing vault-relative snapshot file")
    add_stage_argument(sync)
    record = commands.add_parser("record")
    record.add_argument("--input", required=True, help="vault-relative JSON record file")
    add_stage_argument(record)
    search = commands.add_parser("recall")
    search.add_argument("--project", required=True)
    search.add_argument("--type", required=True, choices=TYPES)
    search.add_argument("--query", required=True)
    args = parser.parse_args(argv)
    try:
        stage = Stage.from_args(args) if args.command in ("sync", "record") else None
        if args.command == "sync":
            path = Path(args.snapshot)
            relative = str(path.relative_to(VAULT.resolve())) if path.is_absolute() else args.snapshot
            data = vault_path(VAULT, relative).read_bytes()
            evidence = {"path": relative, "sha256": sha256(data)}
            values = render_sync(load_json(data), evidence)
            if not values:
                print(json.dumps({"records": 0, "projects": [], "written": [], "unchanged": True}))
                return 0
            plan = render_batch(VAULT, values, session=True, stage=stage)
        elif args.command == "record":
            value = load_json(vault_path(VAULT, args.input).read_bytes())
            values = value if isinstance(value, list) else [value]
            plan = render_batch(VAULT, values, stage=stage)
        else:
            print(json.dumps(recall(VAULT, args.project, args.type, args.query), ensure_ascii=False, sort_keys=True))
            return 0
        print(json.dumps(apply_batch(VAULT, plan, stage), ensure_ascii=False, sort_keys=True))
        return 0
    except (ValueError, OSError, KeyError, TypeError, yaml.YAMLError) as exc:
        print(f"project tracking: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
