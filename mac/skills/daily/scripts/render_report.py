#!/usr/bin/env python3
"""Render the automated [데일리] Telegram report as HTML (parse_mode=HTML).

usage: render_report.py <title> <name>=<done-marker>:<summary>:<log> ...

Each job's summary.txt starts with `STATUS: ...`. The daily job's lines become a one-line metrics header and one
block per project (`Name: a, b, c` -> bold name and short items); update and disk-cleanup become a one-line headline
plus a collapsed (expandable) quote with the details. Lines that ask the owner for something move to one 할 일 list.
The first line stays `<title>` with the `[데일리]` tag and status suffix (ops/FORMAT.md).
"""
import html
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import day_records

ITEM_CHARS = 70        # one line on a phone
ITEMS_PER_PROJECT = 4
DETAIL_CHARS = 100
TODO = re.compile(r"(owner|사장님|소유자).{0,12}(판단|확인|결정|승인)|재시작 필요")
NOISE = re.compile(r"^(로그|증거 경로|summary|요약 파일)\s*[:：]|evidence/|\.out$")
STATS = ("GitHub", "Slack", "Session", "Project queue", "Project refresh", "Git")
PROJECT = re.compile(r"^([A-Za-z][\w.-]*|기타|[가-힣]+):\s*(.+)$")
WEEKDAY = "월화수목금토일"
e = html.escape


def clip(text, limit):
    text = " ".join(text.split()).rstrip(".")
    return text if len(text) <= limit else text[:limit - 1].rstrip(" ,·") + "…"


def read(summary):
    try:
        lines = [l.strip() for l in open(summary, encoding="utf-8").read().splitlines() if l.strip()]
    except FileNotFoundError:
        return "summary 없음", []
    status = lines[0].removeprefix("STATUS:").strip() if lines and lines[0].startswith("STATUS:") else "summary 없음"
    body = [re.sub(r"\s*\((?:백업|home-du|로그)[^)]*\)", "", l.lstrip("-•· ").strip())
            for l in lines[1:] if not NOISE.search(l)]
    return status, body


def split_todo(body):
    todo = [l for l in body if TODO.search(l)]
    return [l for l in body if l not in todo], todo


def failed(name, status, log):
    return (f"<b>{e(name)}</b> · 실패 ({e(status)})\n"
            f"로그 <code>{e(log.replace(os.path.expanduser('~'), '~'))}</code>")


def metrics(record):
    if not record:
        return "활동 범위 확인 불가"
    parts = []
    sources = record.get("sources") or {}
    coverage = record.get("coverage") or {}
    github = sources.get("github")
    if isinstance(github, dict) and coverage.get("github") in ("complete", "done"):
        parts.append(f"커밋 {len(github.get('commits', [])) + len(github.get('local_commits', []))}")
        prs = github.get("pull_requests", [])
        parts.append(f"PR {sum('opened' in row.get('events', []) for row in prs)} 열림 · {sum('merged' in row.get('events', []) for row in prs)} 병합")
    else:
        parts.append("GitHub 범위 확인 불가")
    sessions = sources.get("sessions")
    if isinstance(sessions, dict):
        sessions = sessions.get("rows")
    if isinstance(sessions, list):
        parts.append(f"세션 {len({(row.get('source'), row.get('session_id')) for row in sessions})}" +
                     (" (부분)" if coverage.get("sessions") not in ("complete", "done") else ""))
        if all(row.get("cost_estimate") is not None for row in sessions):
            parts.append(f"추정 ${sum(row['cost_estimate'] for row in sessions):.0f}")
    else:
        parts.append("세션 범위 확인 불가")
    slack = sources.get("slack")
    if isinstance(slack, dict) and coverage.get("slack") in ("complete", "done"):
        count = slack.get("messages_sent")
        if type(count) is int and count >= 0:
            parts.append(f"Slack {count}" + (" (부분)" if slack.get("approximate") else ""))
    else:
        parts.append("Slack 범위 확인 불가")
    return " · ".join(parts)


def daily(name, ok, status, body, log, record):
    if not ok:
        return failed(name, status, log)
    rows, stats, other = [], [], []
    for line in body:
        if line.startswith("데일리 "):
            continue  # run bookkeeping (target date, scan window)
        if line.startswith(STATS):
            stats.append(line)
            continue
        # one summary line may hold two projects: "A: x. B: y"
        for piece in re.split(r"\.\s+(?=[A-Za-z가-힣][\w.-]*:\s)", line):
            m = PROJECT.match(piece)
            if m and m[1] not in ("후보", "수리", "보류", "업데이트"):
                rows.append((m[1], [i for i in re.split(r",\s+|\.\s+", m[2]) if i.strip()]))
            else:
                other.append(piece)
    out = []
    if head := metrics(record):
        out.append(e(head))
    for project, items in rows:
        shown = [f"  · {e(clip(i, ITEM_CHARS))}" for i in items[:ITEMS_PER_PROJECT]]
        if len(items) > ITEMS_PER_PROJECT:
            shown.append(f"  · 외 {len(items) - ITEMS_PER_PROJECT}건")
        out.append(f"<b>{e(project)}</b>\n" + "\n".join(shown))
    if other:
        out.append(quote([clip(l, DETAIL_CHARS) for l in other]))
    return "\n\n".join(out)


def quote(lines):
    return "<blockquote expandable>" + "\n".join(e(l) for l in lines) + "</blockquote>"


def section(name, ok, status, body, log, headline):
    if not ok:
        return failed(name, status, log)
    head = headline(body)
    rest = [clip(l, DETAIL_CHARS) for l in body if l != head[1]]
    return f"<b>{e(name)}</b>  {e(head[0])}" + (("\n" + quote(rest)) if rest else "")


def update_headline(body):
    for line in body:
        if line.startswith("업데이트:"):
            n = len([p for p in line.split(":", 1)[1].split(",") if p.strip()])
            held = next((m[1] for l in body if (m := re.match(r"보류 (\d+)건", l))), None)
            return (f"{n}개 갱신" + (f" · 보류 {held}건" if held else ""), line)
    return ("변경 없음", None)


def disk_headline(body):
    for line in body:
        if m := re.search(r"(\d+\s*Gi)에서 (\d+\s*Gi)", line):
            return (f"여유 {m[1]} → {m[2]}", line)
    return ("완료", None)


def committed_record():
    vault, date = os.environ.get("DAILY_REPORT_VAULT"), os.environ.get("DAILY_REPORT_DATE")
    try:
        return day_records.DayRecords(Path(vault), create=False).read(date) if vault and date else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def main(argv):
    title, specs = argv[0], argv[1:]
    today = datetime.now(timezone(timedelta(hours=9)))
    # "[데일리] 12/05" -> "[데일리] 12/05 (토)"; the status suffix stays last on the first line
    title = re.sub(r"(\d\d/\d\d)", rf"\1 ({WEEKDAY[today.weekday()]})", title, count=1)
    parts, todos = [f"<b>{e(title)}</b>"], []
    for spec in specs:
        name, rest = spec.split("=", 1)
        done, summary, log = rest.split(":", 2)
        status, body = read(summary)
        body, todo = split_todo(body)
        todos += todo
        ok = os.path.isfile(done)
        if name == "작업 기록":
            record = committed_record()
            if ok and record is None:
                parts[0] = parts[0].replace("</b>", " · critical</b>") if "critical" not in parts[0] else parts[0]
                parts.append(failed(name, "커밋된 Daily 기록 또는 영수증 확인 실패", log))
            else:
                parts.append(daily(name, ok, status, body, log, record))
        elif name == "업데이트":
            parts.append(section(name, ok, status, body, log, update_headline))
        else:
            parts.append(section(name, ok, status, body, log, disk_headline))
    if todos:
        parts.append("<b>할 일</b>\n" + "\n".join(f"{i}. {e(clip(t, DETAIL_CHARS))}" for i, t in enumerate(todos, 1)))
    text = "\n\n".join(p for p in parts if p)
    if len(text) > 4000:  # Telegram limit 4096; never cut inside a tag
        text = text[:text.rfind("\n\n", 0, 3900)] + "\n\n…"
    print(text, end="")


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-daily"]:
        sys.exit(0 if committed_record() is not None else 1)
    main(sys.argv[1:])
