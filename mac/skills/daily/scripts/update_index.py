#!/usr/bin/env python3
"""Stage one canonical Efforts hub weekly rollup.

Idempotent: replaces only the `## Weekly Log` section in the shared project stage.
- Promotes any existing "### This Week" → demotes its summary stats to a History row
- Writes new "### This Week" block from week-data JSON
- Inserts section between intro paragraph and `## Generated Docs` (or end of body if none)

Usage:
  update_index.py --project Quantus --week-data "$HOME/Documents/Personal-Vault/.gjc/evidence/daily-YYMMDD/daily_bucket.json" --stage <stage>
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ace_paths import ACE_PATHS

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"
PROJECT_COMPONENT_RE = re.compile(r"[^/\\\x00]+\Z")


def fmt_money(x: float) -> str:
    if x is None:
        return "unknown"
    if not x:
        return "-"
    if x >= 1000:
        return f"${x:,.0f}"
    return f"${x:.2f}"


def compute_by_day(bucket: dict, range_obj: dict) -> str:
    """Returns 'By day' single-line string: 5/04(0) · 5/05(3) · ..."""
    import datetime as _dt
    start = _dt.date.fromisoformat(range_obj["start"])
    counts: dict[str, int] = dict(bucket["session_count_by_date"])
    for c in bucket.get("commits", []) or []:
        date = c.get("date")
        if date:
            counts[date] = counts.get(date, 0) + c.get("count", 1)
    for t in bucket.get("slack_threads", []) or []:
        date = t.get("date")
        if date:
            counts[date] = counts.get(date, 0) + 1
    parts = []
    for offset in range(7):
        d = start + _dt.timedelta(days=offset)
        iso = d.isoformat()
        parts.append(f"{d.month}/{d.day:02d}({counts.get(iso, 0)})")
    return " · ".join(parts)


def compose_this_week(project: str, week: str, range_obj: dict, bucket: dict) -> tuple[str, dict]:
    """Returns (markdown, summary_stats_for_history)."""
    start = range_obj["start"]
    end = range_obj["end"]
    timeline = bucket.get("timeline") or []
    has_activity = (
        timeline or bucket["shipped"] or bucket["opened_prs"] or bucket["commits"]
        or bucket["sessions"] or bucket["slack_threads"] or bucket["slack_decisions"]
        or bucket["session_count"] > 0 or bucket["slack_msgs"] > 0
    )

    summary = {
        "week": week,
        "commits": sum(bucket["commit_count_by_repo"].values()) or len([c for c in bucket["commits"] if not c.get("collapsed")]),
        "prs": sum(pr.get("count", 1) for pr in bucket["shipped"]),
        "sessions": bucket["session_count"],
        "cost": bucket["session_cost"],
        "note": "",
    }

    if not has_activity:
        summary["note"] = "idle"
        by_day = compute_by_day(bucket, range_obj)
        return (
            f"### This Week ({week}) - {start} → {end}\n\n"
            f"*Idle this week.*\n\n"
            f"**By day (session-days + commits + threads)**: {by_day}\n",
            summary,
        )

    # Build summary note: the first thing the Daily Summary says was done, else top shipped title or commit
    first_done = next((item for day in timeline for item in day["did"]), None)
    if first_done:
        summary["note"] = first_done[:60]
    elif bucket["shipped"]:
        summary["note"] = bucket["shipped"][0]["title"][:60]
    elif bucket["opened_prs"]:
        summary["note"] = f"opened: {bucket['opened_prs'][0]['title'][:50]}"
    elif bucket["commits"]:
        # First non-collapsed commit
        for c in bucket["commits"]:
            if not c.get("collapsed"):
                summary["note"] = c["msg"][:60]
                break
        if not summary["note"]:
            summary["note"] = f"{summary['commits']} commits"
    elif bucket["sessions"]:
        summary["note"] = bucket["sessions"][0]["summary"][:60]

    lines = [f"### This Week ({week}) - {start} → {end}", ""]

    # By day count line (always present when active)
    lines.append(f"**By day (session-days + commits + threads)**: {compute_by_day(bucket, range_obj)}")
    lines.append("")

    # What was done, by day, from the Daily Summaries
    if timeline:
        lines.append("**한 일**:")
        for day in timeline:
            label = day["date"][5:].replace("-", "/")
            for item in day["did"]:
                lines.append(f"- {label} {item}")
        open_items = [day["next"] for day in timeline if day.get("next")]
        if open_items:
            lines.append(f"- Next: {open_items[-1]}")
        lines.append("")

    # Shipped
    if bucket["shipped"]:
        lines.append(f"**Shipped** ({len(bucket['shipped'])}):")
        for pr in bucket["shipped"]:
            title = f" - {pr['title']}" if pr.get("title") else ""
            lines.append(f"- {pr['repo']}#{pr['num']}{title} (`merged`)")
        lines.append("")

    # In progress (opened, not merged)
    if bucket["opened_prs"]:
        lines.append(f"**In Progress** ({len(bucket['opened_prs'])}):")
        for pr in bucket["opened_prs"]:
            title = f" - {pr['title']}" if pr.get("title") else ""
            lines.append(f"- {pr['repo']}#{pr['num']}{title} (`{pr['state']}`)")
        lines.append("")

    # Commits summary
    if bucket["commits"] or bucket["commit_count_by_repo"]:
        repo_breakdown = ", ".join(
            f"{repo} {n}" for repo, n in sorted(bucket["commit_count_by_repo"].items(), key=lambda x: -x[1])
        )
        total_commits = summary["commits"]
        lines.append(f"**Commits** ({total_commits}): {repo_breakdown}")
        # Top 3 non-collapsed commit messages
        top = [c["msg"] for c in bucket["commits"] if not c.get("collapsed")][:3]
        if top:
            lines.append("- Top: " + " · ".join(f'"{m}"' for m in top))
        lines.append("")

    # Sessions
    if bucket["session_count"] > 0:
        cost_str = fmt_money(bucket["session_cost"])
        lines.append(f"**Session-days** ({bucket['session_count']}, ~{cost_str})")
        # Top 3 session summaries (non-empty)
        top_sess = [s["summary"] for s in bucket["sessions"] if s["summary"]][:3]
        if top_sess:
            for s in top_sess:
                lines.append(f"- {s}")
        lines.append("")

    # Slack
    if bucket["slack_threads"] or bucket["slack_decisions"] or bucket["slack_msgs"]:
        msg_count = bucket["slack_msgs"]
        dec_count = len(bucket["slack_decisions"])
        thread_count = len(bucket["slack_threads"])
        parts = []
        if msg_count:
            parts.append(f"{msg_count} msgs")
        if thread_count:
            parts.append(f"{thread_count} threads")
        if dec_count:
            parts.append(f"{dec_count} decisions")
        lines.append(f"**Slack** ({', '.join(parts)}):")
        for dec in bucket["slack_decisions"][:5]:
            ch = f" ({dec['channel']})" if dec.get("channel") else ""
            lines.append(f"- Decision: {dec['text']}{ch}")
        for t in bucket["slack_threads"][:3]:
            mine = "" if t.get("mine") is None else f", my {t['mine']}"
            lines.append(f"- Thread {t['channel']}: {t['topic']} ({t['total']} msgs{mine})")
        lines.append("")

    # Decisions log + Activity detail links
    if bucket.get("slack_decisions"):
        lines.append(f"**Decisions this week**: {len(bucket['slack_decisions'])}건 → see [[decisions]]")
        lines.append("")
    lines.append(f"**Detail**: [[activity/{week}]]")
    lines.append("")

    return "\n".join(lines).rstrip() + "\n", summary


HISTORY_TABLE_HEADER = "| Week | Commits | PRs | Sessions | Cost | Note |\n|------|---------|-----|----------|------|------|"


def parse_history_table(section_body: str) -> list[dict]:
    """Extract rows from existing ### History table."""
    rows = []
    lines = section_body.splitlines()
    in_table = False
    for line in lines:
        if line.strip().startswith("| Week"):
            in_table = True
            continue
        if in_table and line.strip().startswith("|---"):
            continue
        if in_table:
            if not line.strip().startswith("|"):
                in_table = False
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) >= 6:
                rows.append({
                    "week": cells[0],
                    "commits": cells[1],
                    "prs": cells[2],
                    "sessions": cells[3],
                    "cost": cells[4],
                    "note": cells[5],
                })
    return rows


def table_text(text: str) -> str:
    """One history table cell: wikilinks become their visible text and a literal pipe is escaped."""
    text = re.sub(r"\[\[[^\]|]*\|([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"\[\[([^\]]*)\]\]", lambda m: m.group(1).removesuffix("/_index").rsplit("/", 1)[-1], text)
    return text.replace("|", "\\|")


def parse_existing_this_week_summary(section_body: str) -> dict | None:
    """Extract minimal stats from a previous ### This Week (week_label) block.

    Returns a row dict suitable for history, or None if not found.
    """
    m = re.search(r"###\s+This Week\s+\(([^)]+)\)\s*(?:-|\N{EM DASH})\s*([^\n]+)\n(.*?)(?=^###\s|\Z)",
                  section_body, re.DOTALL | re.MULTILINE)
    if not m:
        return None
    week = m.group(1).strip()
    body = m.group(3)
    if "*Idle this week.*" in body:
        return {"week": week, "commits": "0", "prs": "0", "sessions": "0", "cost": "-", "note": "idle"}
    # Pull stats heuristically
    commits = "0"
    prs = "0"
    sessions = "0"
    cost = "-"
    note = ""
    m_c = re.search(r"\*\*Commits\*\*\s*\((\d+)\)", body)
    if m_c:
        commits = m_c.group(1)
    m_p = re.search(r"\*\*Shipped\*\*\s*\((\d+)\)", body)
    if m_p:
        prs = m_p.group(1)
    m_s = re.search(r"\*\*(?:Sessions|Session-days)\*\*\s*\((\d+),\s*~(\$[\d,.]+|(?:-|\N{EM DASH}))\)", body)
    if m_s:
        sessions = m_s.group(1)
        cost = m_s.group(2)
    # What the week's Daily Summaries say was done first, else the first shipped title or commit
    m_done = re.search(r"\*\*한 일\*\*:\n-\s+\d\d/\d\d\s+([^\n]+)", body)
    m_n = re.search(r"\*\*Shipped\*\*[^\n]*\n-\s+\S+#\d+\s+(?:-|\N{EM DASH})\s+([^(\n]+?)(?:\s*\(`merged`)", body)
    if m_done:
        note = table_text(m_done.group(1).strip())[:60]
    elif m_n:
        note = table_text(m_n.group(1).strip())[:60]
    else:
        m_top = re.search(r"-\s+Top:\s+\"([^\"]+)\"", body)
        if m_top:
            note = table_text(m_top.group(1))[:60]
    return {"week": week, "commits": commits, "prs": prs, "sessions": sessions, "cost": cost, "note": note}


def build_section(this_week_md: str, history_rows: list[dict]) -> str:
    parts = ["## Weekly Log", "", this_week_md.rstrip(), ""]
    if history_rows:
        parts.append("### History")
        parts.append("")
        parts.append(HISTORY_TABLE_HEADER)
        for r in history_rows:
            parts.append(f"| {r['week']} | {r['commits']} | {r['prs']} | {r['sessions']} | {r['cost']} | {r['note']} |")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def render_file(text: str, project: str, week: str, range_obj: dict, bucket: dict) -> tuple[str, str]:
    fm_match = re.match(r"^---\n.*?\n---\n", text, re.DOTALL)
    body_start = fm_match.end() if fm_match else 0
    body = text[body_start:]

    new_this_week, new_summary = compose_this_week(project, week, range_obj, bucket)

    # Find existing ## Weekly Log section (if any)
    weekly_re = re.compile(r"^## Weekly Log\s*$(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
    existing = weekly_re.search(body)

    history_rows: list[dict] = []
    if existing:
        section_body = existing.group(1)
        history_rows = parse_history_table(section_body)
        # Promote previous This Week
        prev_summary = parse_existing_this_week_summary(section_body)
        if prev_summary and prev_summary["week"] != week:
            # A week rendered again replaces its older history row instead of duplicating it.
            same = [i for i, r in enumerate(history_rows) if r["week"] == prev_summary["week"]]
            if same:
                history_rows[same[0]] = prev_summary
            else:
                history_rows.insert(0, prev_summary)
        # The rendered week is This Week, never also a history row; history runs newest first.
        history_rows = sorted((r for r in history_rows if r["week"] != week), key=lambda r: r["week"], reverse=True)
        # Trim history to last 26 weeks (~6 months)
        history_rows = history_rows[:26]

    new_section = build_section(new_this_week, history_rows)

    if existing:
        gap = "\n" if existing.end() < len(body) else ""
        new_body = body[:existing.start()] + new_section + gap + body[existing.end():]
    else:
        # Insert after Snapshot when present, otherwise before the first H2.
        snap_re = re.compile(r"^## Snapshot\s*$.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)
        sm = snap_re.search(body)
        search_from = sm.end() if sm else 0
        first_h2_after = re.search(r"^## ", body[search_from:], re.MULTILINE)
        if first_h2_after:
            insert_at = search_from + first_h2_after.start()
            new_body = body[:insert_at] + new_section + "\n" + body[insert_at:]
        else:
            separator = "" if not body or body.endswith("\n\n") else "\n" if body.endswith("\n") else "\n\n"
            new_body = body + separator + new_section

    new_text = text[:body_start] + new_body
    return text, new_text


def _configured_path(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"config.json must bind {label}")
    if value.startswith("$HOME/"):
        home = os.environ.get("HOME")
        if not home or not Path(home).is_absolute():
            raise ValueError("HOME must be an absolute path for the configured vault binding")
        path = Path(home) / value[len("$HOME/"):]
    elif value.startswith("$SEOYU_ROOT/"):
        with open(os.environ["SEOYU_PROFILE"], encoding="utf-8") as stream:
            root = json.load(stream)["seoyu_root"]
        path = Path(root) / value[len("$SEOYU_ROOT/"):]
    else:
        path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"configured {label} path must be absolute")
    return Path(os.path.abspath(path))


def _configured_roots(config_path):
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    binding = config.get("knowledge")
    if not isinstance(binding, dict):
        raise ValueError("config.json must bind the knowledge runtime and vault")
    runtime = _configured_path(binding.get("runtime"), "knowledge.runtime")
    vault = _configured_path(binding.get("vault"), "knowledge.vault")
    search = _configured_path(binding.get("search"), "knowledge.search")
    if search != runtime / "bin" / "knowledge":
        raise ValueError("knowledge.search must be the installed search under knowledge.runtime")
    return runtime, vault


def _reject_symlink_components(path):
    cursor = Path(path.anchor)
    for component in Path(path).parts[1:]:
        cursor /= component
        if cursor.is_symlink():
            raise ValueError(f"Symlink path refused: {cursor}")


def _load_core(runtime):
    runtime = Path(runtime)
    install_path = runtime / "install.json"
    release_path = runtime / "state" / "release.json"
    _reject_symlink_components(install_path)
    _reject_symlink_components(release_path)
    install = json.loads(install_path.read_text(encoding="utf-8"))
    release = json.loads(release_path.read_text(encoding="utf-8"))
    if not isinstance(install, dict) or not isinstance(release, dict):
        raise ValueError("Installed knowledge runtime documents are invalid")
    try:
        manifest_sha256 = hashlib.sha256(json.dumps(
            install, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")).hexdigest()
    except (TypeError, ValueError):
        raise ValueError("Installed knowledge manifest is invalid") from None
    if release.get("manifest_sha256") != manifest_sha256:
        raise ValueError("Install document does not match the release manifest")

    source_root_value = install.get("source_root")
    files = install.get("files")
    if (not isinstance(source_root_value, str) or not Path(source_root_value).is_absolute() or
            not isinstance(files, dict)):
        raise ValueError("Installed knowledge bindings are invalid")
    source_root = Path(source_root_value)
    core_relative = "vault-pipeline/vault.py"
    expected = files.get(core_relative)
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Installed knowledge Core hash is missing or invalid")
    core_path = source_root / core_relative
    _reject_symlink_components(core_path)
    if not source_root.is_dir() or not core_path.is_file():
        raise ValueError("Installed knowledge Core is unavailable")
    if hashlib.sha256(core_path.read_bytes()).hexdigest() != expected:
        raise ValueError("Installed knowledge Core does not match the install manifest")

    spec = importlib.util.spec_from_file_location("daily_index_knowledge_vault", core_path)
    if spec is None or spec.loader is None:
        raise ValueError("Canonical knowledge Core is unavailable")
    core = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = core
    spec.loader.exec_module(core)
    return core


def _load_stage_api(vault):
    stage_path = Path(vault) / ACE_PATHS["scripts"] / "_stage.py"
    _reject_symlink_components(stage_path)
    if not stage_path.is_file():
        raise ValueError(f"Project stage helper is unavailable: {stage_path}")
    spec = importlib.util.spec_from_file_location("daily_project_stage_api", stage_path)
    if spec is None or spec.loader is None:
        raise ValueError("Project stage API is unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _validate_stage_binding(stage_value, runtime, vault):
    stage_dir = Path(stage_value)
    if not stage_dir.is_absolute() or ".." in stage_dir.parts:
        raise ValueError("--stage must be an absolute path without '..'")
    stage_dir = Path(os.path.abspath(stage_dir))
    _reject_symlink_components(stage_dir)
    evidence_root = Path(vault) / ".gjc" / "evidence"
    if stage_dir == evidence_root:
        raise ValueError(f"Stage directory must be under {evidence_root}")
    try:
        stage_dir.relative_to(evidence_root)
    except ValueError:
        raise ValueError(f"Stage directory must be under {evidence_root}") from None
    info = stage_dir.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Stage directory is not a directory: {stage_dir}")
    stage_json = stage_dir / "stage.json"
    _reject_symlink_components(stage_json)
    try:
        stage_info = stage_json.lstat()
    except FileNotFoundError:
        raise ValueError(f"Project stage metadata is unavailable: {stage_json}") from None
    if not stat.S_ISREG(stage_info.st_mode):
        raise ValueError(f"Project stage metadata is unavailable: {stage_json}")
    metadata = json.loads(stage_json.read_text(encoding="utf-8"))
    if (not isinstance(metadata, dict) or set(metadata) != {
            "schema", "vault", "runtime", "baseline", "revision"
        } or metadata.get("schema") != "daily.project-stage.v1" or
            metadata.get("vault") != str(vault) or metadata.get("runtime") != str(runtime)):
        raise ValueError("Project stage does not match the configured knowledge runtime and vault")
    if not isinstance(metadata.get("baseline"), str) or not re.fullmatch(
            r"[0-9a-f]{40,64}", metadata["baseline"]):
        raise ValueError("Project stage baseline must be a Git commit SHA")
    if not isinstance(metadata.get("revision"), str) or not re.fullmatch(r"[0-9a-f]{64}", metadata["revision"]):
        raise ValueError("Project stage revision must be a SHA-256 digest")


def update_file(idx_path, project, week, range_obj, bucket, *, stage):
    relative = idx_path.relative_to(stage.vault).as_posix()
    if not stage.exists(idx_path):
        raise ValueError(f"Missing {idx_path}")
    before_text = stage.read_text(idx_path)
    rendered_before, after_text = render_file(before_text, project, week, range_obj, bucket)
    if rendered_before != stage.read_text(idx_path):
        raise RuntimeError(f"Project index changed during rendering: {idx_path}")
    if after_text == before_text:
        return {"status": "unchanged", "path": relative}
    stage.write_text(idx_path, after_text)
    return {"status": "staged", "path": relative}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True, help="Canonical effort name")
    ap.add_argument("--week-data", required=True, help="Path to bucket_week.py JSON output")
    ap.add_argument("--stage", required=True, metavar="DIR")
    ap.add_argument("--provisional", required=True)
    args = ap.parse_args(argv)
    try:
        if not PROJECT_COMPONENT_RE.fullmatch(args.project) or args.project in {".", ".."}:
            raise ValueError("--project must be one canonical Project directory name")
        runtime, vault = _configured_roots(CONFIG_PATH)
        _reject_symlink_components(runtime)
        _reject_symlink_components(vault)
        if not vault.is_dir():
            raise ValueError(f"Configured vault is not a directory: {vault}")
        _validate_stage_binding(args.stage, runtime, vault)
        stage_api = _load_stage_api(vault)
        stage = stage_api.Stage.from_args(args)
        if stage.vault != vault:
            raise ValueError("Project stage vault does not match configured knowledge.vault")
        data = json.loads(Path(args.week_data).read_text(encoding="utf-8"))
        if data.get("provisional_revision") != args.provisional:
            raise ValueError("Weekly input does not match the staged Daily revision")
        week = data["week"]
        range_obj = data["range"]
        bucket = data["projects"].get(args.project)
        if bucket is None:
            raise ValueError(f"Project {args.project!r} not in week data")

        candidates = [vault / ACE_PATHS[key] / args.project / "_index.md"
                      for key in ("on", "ongoing", "simmering", "sleeping")]
        matches = [path for path in candidates if stage.exists(path)]
        if len(matches) != 1:
            raise ValueError(f"Effort {args.project!r} must have exactly one canonical hub")
        idx_path = matches[0]
        result = update_file(
            idx_path,
            args.project,
            week,
            range_obj,
            bucket,
            stage=stage,
        )
        print(f"{result['status']}: {result['path']}")
        return 0
    except Exception as error:
        print(f"update_index: error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
