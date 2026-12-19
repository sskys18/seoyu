#!/usr/bin/env python3
"""sessions.py: view of the owner's Mac coding sessions (herdr panes) through Ovis.

Ovis (herdr web UI) on the paired Mac; cookie in ~/.gajaeway/cookies/ovis.cookies.

  sessions.py list                  one line per pane: id, agent, status, cwd, title
  sessions.py event                 filter one Herdr event against data/sessions-watch.json; prints nothing when it
                                    is unwatched or uninteresting and removes terminal panes from the watch list.
  sessions.py pane <workspace-label> the agent pane of the herdr workspace with that label (security: the fix session)
  sessions.py read <pane> [lines]   the pane's recent output (default 60 lines)
  sessions.py send <pane> <text>    type text into the pane and press Enter, and watch that pane until it finishes.
                                    Owner approval first (AGENTS.md).
  sessions.py open <dir> <label> <text>
                                    open a new herdr workspace <label> in Mac folder <dir> (~ allowed) running gjc,
                                    wait until gjc is ready, type <text>, and watch the pane. Prints the pane id and
                                    records the workspace in data/sessions-opened.json.
  sessions.py close <pane>          close the workspace that `open` created for <pane>; refuses any other workspace
                                    (owner-opened sessions are never closed).

Fails with a clear message when the Mac is asleep/offline (Ovis unreachable).
"""
import http.cookiejar
import fcntl
import json
import os
from pathlib import PurePosixPath
import sys
import time
import urllib.parse
import urllib.request

_PROFILE = json.load(open(os.environ["SEOYU_PROFILE"]))
BASE = _PROFILE["sessions_base_url"]
MAC_HOME = PurePosixPath(_PROFILE["mac_home"])


def mac_path(path):
    """Absolute Mac path for `path`; `~` is the Mac user's home, not this host's."""
    text = str(path)
    if text == "~" or text.startswith("~/"):
        text = str(MAC_HOME) + text[1:]
    result = PurePosixPath(text)
    if not result.is_absolute():
        raise ValueError(f"expected an absolute or ~ Mac path: {text}")
    return result
HOME = os.path.expanduser("~/.gajaeway")
WATCH = f"{HOME}/workspace/data/sessions-watch.json"
WATCH_LOCK = f"{WATCH}.lock"
OPENED = f"{HOME}/workspace/data/sessions-opened.json"
_opener = None


def opener():
    global _opener
    if _opener is None:
        jar = http.cookiejar.MozillaCookieJar(f"{HOME}/cookies/ovis.cookies")
        jar.load(ignore_discard=True, ignore_expires=True)
        _opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    return _opener


class Unreachable(SystemExit):
    pass


def call(path, body=None):
    headers = {"origin": BASE}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers.update({"content-type": "application/json", "x-herdr-machine": "1"})
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with opener().open(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"ovis {path}: HTTP {e.code} {e.read()[:200].decode(errors='replace')}")
    except OSError as e:
        raise Unreachable("ovis unreachable (Mac asleep or offline)") from e


def panes():
    snap = call("/api/session")["snapshot"]
    out = []
    for p in snap["panes"]:
        if not p.get("agent"):
            continue
        out.append({
            "pane": p["pane_id"],
            "agent": p.get("agent"),
            "status": p.get("agent_status") or "unknown",
            "cwd": (p.get("cwd") or "").replace(str(MAC_HOME), "~", 1),
            "title": p.get("title") or "",
        })
    return out


def load_watch():
    try:
        with open(WATCH) as f:
            return set(json.load(f))
    except FileNotFoundError:
        return set()


def lock_watch():
    os.umask(0o077)
    fd = os.open(WATCH_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def unlock_watch(fd):
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def save_watch(w):
    os.umask(0o077)
    with open(WATCH + ".tmp", "w") as f:
        json.dump(sorted(w), f)
    os.replace(WATCH + ".tmp", WATCH)


def load_opened():
    try:
        with open(OPENED) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_opened(o):
    os.umask(0o077)
    with open(OPENED + ".tmp", "w") as f:
        json.dump(o, f, sort_keys=True)
    os.replace(OPENED + ".tmp", OPENED)


def record_opened(pane, workspace):
    fd = lock_watch()
    try:
        opened = load_opened()
        opened[pane] = workspace
        save_opened(opened)
    finally:
        unlock_watch(fd)


def close(pane):
    """Close the workspace `open` created for pane. Owner-opened workspaces are not in the record and are refused."""
    fd = lock_watch()
    try:
        workspace = load_opened().get(pane)
    finally:
        unlock_watch(fd)
    if not workspace:
        sys.exit(f"pane {pane}: not opened by sessions.py open; refusing to close")
    call("/api/workspace/close", {"workspace_id": workspace})
    fd = lock_watch()
    try:
        opened = load_opened()
        opened.pop(pane, None)
        save_opened(opened)
        watch = load_watch()
        if pane in watch:
            watch.remove(pane)
            save_watch(watch)
    finally:
        unlock_watch(fd)
    return workspace


def send(pane, text):
    call("/api/pane/input", {"pane_id": pane, "text": text})
    fd = lock_watch()
    try:
        watch = load_watch()
        watch.add(pane)
        save_watch(watch)
    finally:
        unlock_watch(fd)
    # Ovis rejects key-only input (missing_text) and ignores keys next to empty text; a carriage return submits.
    # Add the watch before submitting so the event listener cannot race the first status change.
    call("/api/pane/input", {"pane_id": pane, "text": "\r"})


def event():
    raw = sys.stdin.buffer.read(4097)
    if len(raw) > 4096:
        sys.exit("event exceeds 4096 bytes")
    try:
        item = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        sys.exit(f"invalid event JSON: {e}")
    if not isinstance(item, dict) or set(item) != {"pane", "status", "prev", "ts"}:
        sys.exit("event must contain exactly pane, status, prev, and ts")
    pane, status, prev, ts = (item[k] for k in ("pane", "status", "prev", "ts"))
    if not isinstance(pane, str) or not pane or not isinstance(status, str):
        sys.exit("event pane and status must be strings")
    if prev is not None and not isinstance(prev, str):
        sys.exit("event prev must be a string or null")
    if not isinstance(ts, str) or not ts:
        sys.exit("event ts must be a non-empty string")

    fd = lock_watch()
    try:
        if status == "GONE":
            # a workspace closed outside `close` (owner or Herdr) must not stay recorded as ours
            opened = load_opened()
            if opened.pop(pane, None):
                save_opened(opened)
        watch = load_watch()
        if pane not in watch:
            return
        # a late start event right after open (unknown/null -> idle) is the prompt becoming ready, not the end
        starting = status == "idle" and prev in (None, "unknown")
        terminal = status in ("done", "idle", "error", "GONE") and not starting
        if terminal:
            watch.remove(pane)
            save_watch(watch)
    finally:
        unlock_watch(fd)

    if status not in ("blocked", "done", "idle", "error", "GONE") or starting:
        return
    print(json.dumps(item, ensure_ascii=False, separators=(",", ":")))


def line(p):
    return f"{p['pane']} {p['agent']} {p['status']} {p['cwd']} | {p['title']}"


def open_workspace(folder, label, text):
    made = call("/api/workspace/create", {"cwd": folder, "label": label, "agent": {"kind": "gjc"}})
    pane = made["pane_id"]
    if not made.get("agent_started"):
        sys.exit(f"workspace {made.get('workspace_id')} pane {pane}: gjc did not start: {made.get('error')}")
    # gjc reports idle once its prompt accepts input; typing earlier is lost
    for _ in range(60):
        p = next((p for p in panes() if p["pane"] == pane), None)
        if p and p["status"] == "idle":
            break
        time.sleep(2)
    else:
        sys.exit(f"pane {pane}: gjc not ready after 120s; nothing typed")
    record_opened(pane, made["workspace_id"])
    send(pane, text)
    return pane


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        for p in panes():
            print(line(p))
    elif cmd == "event" and len(sys.argv) == 2:
        event()
    elif cmd == "pane" and len(sys.argv) == 3:
        snap = call("/api/session")["snapshot"]
        ws = [w["workspace_id"] for w in snap["workspaces"] if w.get("label") == sys.argv[2]]
        found = [p["pane_id"] for p in snap["panes"] if p.get("agent") and p["workspace_id"] in ws]
        if len(found) != 1:
            sys.exit(f"workspace {sys.argv[2]!r}: expected one agent pane, found {len(found)}")
        print(found[0])
    elif cmd == "read" and len(sys.argv) >= 3:
        lines = sys.argv[3] if len(sys.argv) > 3 else "60"
        q = urllib.parse.urlencode({"pane_id": sys.argv[2], "source": "recent", "lines": lines})
        print(call(f"/api/pane/read?{q}")["read"]["text"])
    elif cmd == "send" and len(sys.argv) >= 4:
        send(sys.argv[2], " ".join(sys.argv[3:]))
        print("sent; watching", sys.argv[2])
    elif cmd == "open" and len(sys.argv) >= 5:
        folder = str(mac_path(sys.argv[2]))
        pane = open_workspace(folder, sys.argv[3], " ".join(sys.argv[4:]))
        print(pane)
    elif cmd == "close" and len(sys.argv) == 3:
        print("closed", sys.argv[2], "workspace", close(sys.argv[2]))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
