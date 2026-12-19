#!/usr/bin/env python3
"""stars.py: GitHub stars of sskys18 for the stars-brief monitor (public API, no token, read-only).

  stars.py pending         JSON: unbriefed stars discovered after the initial snapshot
  stars.py readme <owner/repo>   README text (first 12000 chars)
  stars.py mark <owner/repo>...  record repos as briefed
State: data/stars/state.json {"briefed": [...], "first_seen": {repo: "seed" or ISO timestamp}}.
Initial stars are never queued. Later additions remain pending until marked.
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

USER = "sskys18"
STATE = os.path.expanduser("~/.gajaeway/workspace/data/stars/state.json")


def get(url, accept="application/vnd.github.star+json"):
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "seoyu-stars"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{url}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}")


def stars():
    out, page = [], 1
    while True:
        batch = get(f"https://api.github.com/users/{USER}/starred?per_page=100&page={page}")
        for s in batch:
            r = s["repo"]
            out.append({"repo": r["full_name"], "starred_at": s["starred_at"], "description": r["description"] or "",
                        "language": r["language"], "stars": r["stargazers_count"], "pushed_at": r["pushed_at"],
                        "topics": r.get("topics", []), "url": r["html_url"], "archived": r["archived"]})
        if len(batch) < 100:
            return out
        page += 1


def load():
    if not os.path.exists(STATE):
        return None
    return json.load(open(STATE))


def save(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(state, open(tmp, "w"), indent=1, sort_keys=True)
    os.replace(tmp, STATE)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "pending" and len(sys.argv) == 2:
        state = load()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        all_stars = stars()
        if state is None:
            state = {"briefed": [], "first_seen": {s["repo"]: "seed" for s in all_stars}}
        for s in all_stars:
            state["first_seen"].setdefault(s["repo"], now)
        save(state)
        briefed = set(state["briefed"])
        new = [dict(s, kind="new") for s in all_stars
               if s["repo"] not in briefed and state["first_seen"][s["repo"]] != "seed"]
        print(json.dumps({"total": len(all_stars), "unbriefed": len(new), "items": new},
                         ensure_ascii=False, indent=1))
    elif cmd == "readme" and len(sys.argv) == 3:
        r = get(f"https://api.github.com/repos/{sys.argv[2]}/readme", "application/vnd.github+json")
        print(base64.b64decode(r["content"]).decode(errors="replace")[:12000])
    elif cmd == "mark" and len(sys.argv) > 2:
        state = load()
        if state is None:
            sys.exit("no state: run pending first")
        state["briefed"] = sorted(set(state["briefed"]) | set(sys.argv[2:]))
        save(state)
        print("marked", len(sys.argv) - 2)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
