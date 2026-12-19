#!/opt/homebrew/bin/python3
"""Answer gajae-way's GJC session searches on demand (owner 2026-11-20: search when needed, no index).

launchd KeepAlive job io.seoyu.gjc-search. Loops on `ssh <OCI> wait` (forced command
oci-gajaeway/ops/gjc-search-relay.sh): OCI holds the call up to 25 s and returns one request line
{"id", "terms": [...]} or nothing. The Mac searches its raw session files and sends the answer back with `reply <id>`.
OCI never connects to the Mac; when this job is not polling (Mac asleep), OCI reports the Mac offline at once.

Search: every top-level GJC session (~/.gjc/agent/sessions/*/*.jsonl, all dates; about 1 s with ripgrep) that contains
every term, case-insensitive. The 12 most recent matching sessions are read: per session its cwd, title (first request)
and start, and up to 6 matching passages from user, assistant and tool-result text, newest first. Credential-looking
lines are dropped. For each matching cwd that is a git repository: docs/handoff.md lines with a term and the last
8 commits. Subagent transcripts are not searched (58 s for 90 days); their results appear in the parent's turns.
"""
import datetime as dt
import json
import os
import re
import subprocess
import time
from pathlib import Path

HOME = Path.home()
SESSIONS = HOME / ".gjc/agent/sessions"
with open(os.environ["SEOYU_PROFILE"]) as _profile_file:
    SSH_TARGET = json.load(_profile_file)["oci_ssh_target"]
SSH = ["ssh", "-i", str(HOME / ".ssh/gajaeway_gjc_search"), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
       "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=10", "-T", SSH_TARGET]
RG = "/opt/homebrew/bin/rg"  # launchd PATH has no Homebrew
KST = dt.timezone(dt.timedelta(hours=9))
MAX_SESSIONS, MAX_PASSAGES, WIDTH = 12, 6, 300
REDACT = re.compile(r"(xox[abprs]-|sk-[A-Za-z0-9]{16}|ghp_|github_pat_|AKIA[0-9A-Z]{12}|-----BEGIN [A-Z ]*PRIVATE KEY|"
                    r"(?i:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*\S{8,})")


def log(msg):
    print(f"{dt.datetime.now(KST).isoformat(timespec='seconds')} {msg}", flush=True)


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
    return ""


def at_kst(ts):
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(KST).strftime("%m/%d %H:%M")
    except (ValueError, AttributeError):
        return ""


def passages(text, terms):
    low = text.lower()
    out = []
    for t in terms:
        i = low.find(t)
        if i >= 0:
            s = text[max(0, i - WIDTH // 2): i + WIDTH // 2].replace("\n", " ")
            if not REDACT.search(s):
                out.append(s)
    return out


def read_session(path, terms):
    head, first, hits = {}, "", []
    with path.open(errors="replace") as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "session":
                head = d
                continue
            m = d.get("message") or {}
            role = m.get("role")
            if d.get("type") != "message" or role not in ("user", "assistant", "toolResult"):
                continue
            t = text_of(m.get("content"))
            if role == "user" and not first and t.strip():
                first = t.strip().replace("\n", " ")[:120]
            for p in passages(t, terms):
                hits.append({"at": at_kst(d.get("timestamp")), "role": role, "text": p})
    return {"session": head.get("id", path.stem), "cwd": (head.get("cwd") or "").replace(str(HOME), "~"),
            "started": at_kst(head.get("timestamp")), "title": first, "passages": hits[-MAX_PASSAGES:][::-1]}


def repo(cwd, terms):
    p = Path(cwd.replace("~", str(HOME), 1))
    if not (p / ".git").exists():
        return None
    handoff = p / "docs/handoff.md"
    lines = [l for l in handoff.read_text(errors="replace").splitlines()
             if any(t in l.lower() for t in terms) and not REDACT.search(l)][:10] if handoff.exists() else []
    log_ = subprocess.run(["git", "-C", str(p), "log", "-8", "--format=%cs %h %s"], capture_output=True, text=True,
                          timeout=15).stdout.strip()
    return {"cwd": cwd, "handoff": lines, "commits": log_}


def search(terms):
    terms = [t.lower() for t in terms if len(t) >= 2][:6]
    if not terms:
        return {"error": "no usable term"}
    t0 = time.time()
    files = subprocess.run([RG, "-l", "-F", "-i", "--max-depth", "2", "-g", "*.jsonl", terms[0], str(SESSIONS)],
                           capture_output=True, text=True, timeout=60).stdout.split()
    for t in terms[1:]:
        if not files:
            break
        files = subprocess.run([RG, "-l", "-F", "-i", t, *files], capture_output=True, text=True,
                               timeout=60).stdout.split()
    paths = sorted((Path(f) for f in files), key=lambda p: p.stat().st_mtime, reverse=True)
    sessions = [read_session(p, terms) for p in paths[:MAX_SESSIONS]]
    repos = [r for r in (repo(c, terms) for c in dict.fromkeys(s["cwd"] for s in sessions if s["cwd"])) if r]
    return {"terms": terms, "matched_sessions": len(paths), "shown": len(sessions), "seconds": round(time.time() - t0, 1),
            "sessions": sessions, "repos": repos}


def main():
    log("serving")
    while True:
        try:
            r = subprocess.run(SSH + ["wait"], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            continue
        if r.returncode:
            log(f"wait failed: {r.stderr.strip()[:200]}")
            time.sleep(15)
            continue
        line = r.stdout.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            rid = req["id"]
            assert re.fullmatch(r"[0-9a-f]{32}", rid)
            res = search([str(t) for t in req["terms"]])
        except Exception as e:  # a bad request still gets an answer so OCI does not wait out its timeout
            rid = rid if "rid" in locals() and isinstance(rid, str) and re.fullmatch(r"[0-9a-f]{32}", rid) else None
            res = {"error": repr(e)[:300]}
            if not rid:
                log(f"bad request: {line[:200]}")
                continue
        out = json.dumps(res, ensure_ascii=False)
        subprocess.run(SSH + ["reply", rid], input=out, text=True, capture_output=True, timeout=60)
        log(f"{rid[:8]} {res.get('matched_sessions', 'err')} sessions {res.get('seconds', '')}s")


if __name__ == "__main__":
    main()
