#!/usr/bin/env python3
"""Render the blog's /usage/ page inside the standalone blog shell (blog_shell.py): AI usage of every connected model,
from data/ai-work.db (Mac GJC, Codex and Claude Code sessions) plus gajae-way's own broker session logs on OCI. A usage
report: yesterday vs the day before and the same weekday last week, usage by model and surface, where it goes, and
rule-based proposals to cut it.

Usage: ai-work-page.py <ai-work.db> <gajae-way sessions dir> <out dir>. Self-contained HTML.
Times in KST. Company projects are grouped and session labels are anonymous.
"""

from __future__ import annotations

import collections
import statistics
import html
import json
import math
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blog_shell import wrap  # noqa: E402
from usage_components import accumulate

KST = timezone(timedelta(hours=9))
E = html.escape
WORKFLOWS = {"ralplan", "ultragoal", "deep-interview", "autoresearch"}


def kst(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, KST)


def iso_ts(s: str | None) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else 0.0


def how(s: dict) -> str:
    """One line on how the work was done."""
    parts = []
    skills = json.loads(s["skills"])
    wf = [k for k in skills if k in WORKFLOWS]
    if wf:
        parts.append("→".join(wf))
    if s["subagents"]:
        parts.append(f"subagents {s['subagents']}")
    if s["browser"]:
        parts.append(f"browser {s['browser']}")
    tools = json.loads(s["tools"])
    edits = sum(v for k, v in tools.items() if k in ("edit", "write", "Edit", "Write", "apply_patch", "MultiEdit"))
    shell = sum(v for k, v in tools.items() if k in ("bash", "Bash", "shell", "exec_command", "local_shell_call"))
    reads = sum(v for k, v in tools.items() if k in ("read", "search", "find", "Read", "Grep", "Glob"))
    if edits:
        parts.append(f"edits {edits}")
    if shell:
        parts.append(f"shell {shell}")
    if reads:
        parts.append(f"reads {reads}")
    return " · ".join(parts) or "Conversation only"


def load(db: Path, since: float):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    sessions = [dict(r) for r in con.execute('select tool, project, company, start, "end", requests, tools, '
                                             'subagents, browser, skills, tokens, active, days, day_usage '
                                             'from sessions order by "end" desc, tool, id') if iso_ts(r["end"]) >= since]
    collected = int((con.execute("select v from meta where k='collected'").fetchone() or ["0"])[0])
    con.close()
    return sessions, collected


def model_name(m: str) -> str:
    return m.split("/")[-1]


def compare(sessions) -> list[tuple[str, int, float, float, float]]:
    """Work-style comparison over sessions with real work (>5 min active): (label, n, tokens/request, tokens/hour,
    requests/hour) medians. Tokens per request is the cost of one ask; it is what the proposals cite."""
    xs = [x for x in sessions if x["requests"] and x["active"] > 300]

    def row(label, f):
        g = [x for x in xs if f(x)]
        if len(g) < 3:
            return None
        return (label, len(g), statistics.median(x["tokens"] / x["requests"] for x in g),
                statistics.median(x["tokens"] / (x["active"] / 3600) for x in g),
                statistics.median(x["requests"] / (x["active"] / 3600) for x in g))
    wf = lambda x: bool(set(json.loads(x["skills"])) & WORKFLOWS)
    multi = lambda x: len(json.loads(x["days"])) > 1
    rows = [row("All work", lambda x: True),
            row("Direct work, no workflow", lambda x: not wf(x)), row("ralplan or ultragoal", wf),
            row("No subagents", lambda x: x["subagents"] == 0), row("20+ subagents", lambda x: x["subagents"] >= 20),
            row("Single-day sessions", lambda x: not multi(x)), row("Multi-day sessions", multi),
            row("20+ browser actions", lambda x: x["browser"] > 20)]
    return [r for r in rows if r]


def proposals(sessions) -> list[tuple[str, str, str]]:
    """(title, evidence, action) from the 7-day data, biggest saving first. Rules only fire on real numbers."""
    out = []
    total_tok = sum(s["tokens"] for s in sessions) or 1
    cmp = {r[0]: r for r in compare(sessions)}

    def ratio(a, b):
        return f" Tokens per request were {cmp[a][2] / cmp[b][2]:.0f}x." if a in cmp and b in cmp and cmp[b][2] else ""
    # Mac: workflows
    wf = [s for s in sessions if set(json.loads(s["skills"])) & WORKFLOWS]
    wf_tok = sum(s["tokens"] for s in wf)
    if wf and wf_tok / total_tok >= .2:
        out.append(("Use fewer planning workflows",
                    f"{len(wf)} workflow sessions used {wf_tok / total_tok * 100:.0f}% of all tokens." + ratio("ralplan or ultragoal", "Direct work, no workflow"),
                    "Start well-scoped work with implementation. Use ralplan only for large changes that need agreement on the plan."))
    # Mac: subagent fan-out
    fan = sorted((s for s in sessions if s["subagents"] >= 50), key=lambda s: -s["subagents"])
    if fan:
        fan_tok = sum(s["tokens"] for s in fan)
        out.append(("Limit parallel subagents",
                    f"{len(fan)} sessions launched 50+ subagents (maximum {fan[0]['subagents']}), using {fan_tok / total_tok * 100:.0f}% of tokens." + ratio("20+ subagents", "No subagents"),
                    "Keep exploration and review to 2 to 4 subagents, with separate scopes so agents do not reread the same files."))
    # Mac: long resumed sessions (context keeps growing)
    long = [s for s in sessions if iso_ts(s["end"]) - iso_ts(s["start"]) > 86400 and s["tokens"] > 50e6]
    if long:
        lt = sum(s["tokens"] for s in long)
        out.append(("End sessions that span multiple days",
                    f"{len(long)} large sessions lasting over a day used {lt / total_tok * 100:.0f}% of tokens." + ratio("Multi-day sessions", "Single-day sessions") + " Longer conversations repeat earlier context on each request.",
                    "Summarize finished work with /handoff, then continue in a new session."))
    # Mac: small asks that ballooned
    blow = [s for s in sessions if s["requests"] <= 3 and sum(json.loads(s["tools"]).values()) >= 150]
    if blow:
        out.append(("Keep small questions from becoming large tasks",
                    f"{len(blow)} sessions had 3 or fewer requests and 150+ tool calls.",
                    "For questions only, state the scope explicitly, for example: 'research only, do not edit'."))
    return out


def record(day, platform, surface, model, *, detail=None, **values):
    row = dict.fromkeys(('project', 'session', 'end', 'how', 'hours', 'requests', 'calls', 'tokens',
                         'cost', 'parts', 'counts', 'savings', 'startDay', 'endDay'))
    row.update(day=day, platform=platform, surface=surface, model=model, **values)
    if model:
        row.setdefault('missingCost', int(row['cost'] is None))
    if detail:
        row.update(parts=detail['cost'], counts=detail['tokens'] if detail['measured'] else None,
                   savings=detail['savings'] if detail['priced'] else None,
                   itemized=detail['turns'], measured=detail['measured'], priced=detail['priced'])
    return row


def oci_usage(root, since, now):
    rows, components = {}, collections.defaultdict(dict)
    for path in root.glob('*/**/*.jsonl'):
        if path.stat().st_mtime < since:
            continue
        with path.open(errors='replace') as stream:
            for line in stream:
                if '"assistant"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                message = event.get('message') or {}
                if message.get('role') != 'assistant' or not message.get('model'):
                    continue
                ts = iso_ts(event.get('timestamp'))
                if not since <= ts <= now:
                    continue
                day, model = kst(ts).date().isoformat(), model_name(message['model'])
                usage = message.get('usage') or {}
                accumulate(components[day], model, usage)
                row = rows.setdefault((day, model), dict(calls=0, cost=None, tokens=None, missingCost=0))
                row['calls'] += 1
                amount = (usage.get('cost') or {}).get('total')
                if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0:
                    row['cost'] = (row['cost'] or 0) + amount
                else:
                    row['missingCost'] += 1
                tokens = usage.get('totalTokens')
                if type(tokens) is int and tokens >= 0:
                    row['tokens'] = (row['tokens'] or 0) + tokens
    return [record(day, 'OCI', 'OCI gajae-way', model, detail=components[day].get(model), **row)
            for (day, model), row in rows.items()]


def mac_rows(sessions, today):
    first = (today - timedelta(days=29)).isoformat()
    last = today.isoformat()
    for number, session in enumerate(sessions, 1):
        end = kst(iso_ts(session['end']))
        end_day = end.date().isoformat()
        info = dict(session=f'Session {number}', project='Company' if session['company'] else session['project'],
                    startDay=kst(iso_ts(session['start'])).date().isoformat(), endDay=end_day)
        surface = 'Mac ' + session['tool']
        active = json.loads(session['days'])
        usage = json.loads(session['day_usage'] or '{}')
        for day in sorted(set(active) | set(usage) | {end_day}):
            if not first <= day <= last:
                continue
            if day in active or day == end_day:
                yield record(day, 'Mac', surface, '', **info, how=how(session),
                             hours=active[day] / 3600 if day in active else None,
                             end=end.strftime('%H:%M') if day == end_day else None,
                             requests=session['requests'] if day == end_day else None)
            data = usage.get(day, {})
            groups = data.get('components', {})
            models = data.get('models', [])
            cost, tokens = data.get('cost'), data.get('tokens')
            if len(models) == 1 or not groups:
                model = model_name(models[0]) if len(models) == 1 else 'Mixed or unknown'
                yield record(day, 'Mac', surface, model, **info, cost=cost, tokens=tokens,
                             detail=next(iter(groups.values()), None), missingCost=int(cost is None))
                continue
            for name, detail in groups.items():
                amount = sum(detail['cost'].values()) if cost is not None else None
                count = sum(detail['tokens'].values()) if tokens is not None and detail['measured'] else None
                yield record(day, 'Mac', surface, model_name(name), **info, detail=detail, cost=amount, tokens=count)
                if amount is not None:
                    cost -= amount
                if count is not None:
                    tokens -= count
            if cost is None or tokens is None or cost > 1e-7 or tokens:
                yield record(day, 'Mac', surface, 'Mixed or unknown', **info, tokens=tokens,
                             cost=max(0, cost) if cost is not None else None, missingCost=int(cost is None))


def weekly_notes(sessions):
    o = ['<details id="weekly-notes"><summary>Mac work patterns · sessions ending in the last seven days</summary>']
    # Work-style efficiency comparison. These are token-throughput metrics, not money.
    rows = compare(sessions)
    if rows:
        base = rows[0][2] or 1
        o.append("<section class=report-section id=work-style><h2>Work-style cost analysis</h2>"
                 "<p>Weekly session medians · sessions with more than five minutes of active work</p><table class=compact>"
                 "<thead><tr><th scope=col>Work style</th><th scope=col class=n>Sessions</th>"
                 "<th scope=col>Tokens per request</th><th scope=col class=n>Tokens per hour</th>"
                 "<th scope=col class=n>Requests per hour</th></tr></thead><tbody>")
        for label, n, tpr, tph, rph in rows:
            o.append(f"<tr><th scope=row>{E(label)}</th><td data-label=Sessions class=n>{n}</td><td data-label='Tokens per request' class=n>"
                     f"{tpr / 1e6:.1f}M <span class=muted>(x{tpr / base:.1f})</span></td>"
                     f"<td data-label='Tokens per hour' class=n>{tph / 1e6:.0f}M</td><td data-label='Requests per hour' class=n>{rph:.1f}</td></tr>")
        o.append("</tbody></table><p class=note>Tokens per request are a throughput-based cost, not a currency estimate. "
                 "Fewer tokens for the same result indicate greater efficiency.</p></section>")

    # Recommendations retain the existing rule-based conditions and order.
    props = proposals(sessions)
    o.append("<section class=report-section id=recommendations><h2>Ways to use less</h2>"
             "<p>Suggestions based on recent Mac sessions</p><ol class=props>")
    for i, (title, ev, act) in enumerate(props, 1):
        o.append(f"<li><span class=pn>{i}</span><div><b>{E(title)}</b><p class=ev>{E(ev)}</p><p>{E(act)}</p></div></li>")
    if not props:
        o.append("<li><div><b>No clear waste found</b></div></li>")
    o.append("</ol></section>")

    return ''.join(o) + '</details>'


def render(sessions, oci, collected, now):
    today = kst(now).date()
    rows = list(mac_rows(sessions, today)) + oci
    payload = json.dumps(dict(today=today.isoformat(), rows=rows), ensure_ascii=False,
                         allow_nan=False, separators=(',', ':')).replace('<', r'\u003c')
    stamp = kst(collected).strftime('%b %d, %Y at %H:%M KST') if collected else 'Unavailable'
    if collected and now - collected > 10800:
        stamp += ' · Mac data is over three hours old'
    week = [s for s in sessions if 0 <= (today - kst(iso_ts(s['end'])).date()).days < 7]
    style = Path(__file__).with_name('usage_dashboard.css').read_text()
    script = Path(__file__).with_name('usage_dashboard.js').read_text()
    body = (f'<div class=lead><h1>AI usage</h1><p>Mac updated {stamp}</p></div>'
            '<div id="analytics"></div>' + weekly_notes(week) +
            f'<script id="usage-data" type="application/json">{payload}</script><script>{script}</script>'
            '<details><summary>Sources and coverage</summary><p>KST calendar dates. Today is partial. '
            'Mac metadata refreshes hourly. OCI includes broker subagents. Older history can be incomplete. '
            'Requests are assigned to session end dates. Active hours can overlap. '
            'API estimates are not subscription charges. Missing prices are excluded, not counted as zero. '
            'Cache savings use comparable input prices on the same turn, net of read and write charges.</p></details>')
    return wrap('AI usage', 'usage/index', style, body)


def main() -> None:
    db, oci_root, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    now = time.time()
    since = (kst(now).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=29)).timestamp()
    sessions, collected = load(db, since)
    page = render(sessions, oci_usage(oci_root, since, now), collected, now)
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / ".index.html.tmp"
    tmp.write_text(page)
    tmp.chmod(0o644)
    tmp.replace(out / "index.html")


if __name__ == "__main__":
    main()
