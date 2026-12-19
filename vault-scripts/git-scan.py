#!/usr/bin/env python3
"""Cache one local Git ownership scan per KST day and input version."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo

from _stage import Stage, add_stage_argument, _reject_symlink_components
from ace_paths import ACE_PATHS
from aggregate import hub

HOME = Path.home()
VAULT = Path(__file__).resolve().parents[2]
ALIASES = VAULT / ACE_PATHS["aliases"]
with open(os.environ["SEOYU_PROFILE"], encoding="utf-8") as profile_file:
    PROFILE = json.load(profile_file)
REPO_ROOTS = [Path(root).expanduser() for root in PROFILE["repo_roots"]]
EXTRA_REPOS = [VAULT]
GIT_AUTHORS = PROFILE["github_users"]
sys.path.insert(0, str(HOME / ".gjc/agent/skills/daily/scripts"))


def discover_repos():
    repos = []
    for root in REPO_ROOTS:
        if root.is_dir():
            repos.extend(entry for entry in root.iterdir() if entry.is_dir() and (entry / ".git").exists())
    repos.extend(path for path in EXTRA_REPOS if path.is_dir() and (path / ".git").exists())
    return sorted(set(repos))


def git_count(repo, since, until, authors=None):
    counts = []
    for author in [None] if authors is None else authors:
        command = ["git", "-C", str(repo), "log", f"--since={since}", f"--until={until}", "--oneline"]
        if author:
            command.append(f"--author={author}")
        result = subprocess.run(command, capture_output=True, timeout=30)
        if result.returncode:
            raise RuntimeError(f"Git scan failed for {repo}: {result.stderr.decode(errors='replace').strip()}")
        counts.append(len(result.stdout.splitlines()))
    return sum(counts)


def scan(day=None, provisional=None):
    import match_projects
    day = day or datetime.now(ZoneInfo("Asia/Seoul")).strftime("%y%m%d")
    start = datetime.strptime("20" + day, "%Y%m%d").replace(tzinfo=ZoneInfo("Asia/Seoul"))
    since = (start - timedelta(days=90)).isoformat()
    until = (start + timedelta(days=1) - timedelta(seconds=1)).isoformat()
    index, _names = match_projects.load_index(ALIASES)
    version = hashlib.sha256(ALIASES.read_bytes() + Path(__file__).read_bytes() +
                             json.dumps([str(p) for p in REPO_ROOTS] + [GIT_AUTHORS, provisional]).encode()).hexdigest()
    directory = VAULT / ".gjc/evidence/daily-records/git-scan"
    _reject_symlink_components(directory)
    directory.mkdir(parents=True, exist_ok=True)
    _reject_symlink_components(directory)
    path = directory / f"{day}-{version}.json"
    lock_fd = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("Git scan cache is a symlink")
        if path.exists():
            cached = json.loads(path.read_text())
            if cached.get("date") != day or cached.get("input_version") != version:
                raise ValueError("Git scan cache identity mismatch")
            return cached
        aggregate = defaultdict(lambda: {"solo": 0, "total": 0, "repos": []})
        unmatched = []
        for repo in discover_repos():
            canonical = match_projects.resolve(str(repo), index)
            if canonical is None:
                unmatched.append(repo.name)
                continue
            solo, total = git_count(repo, since, until, GIT_AUTHORS), git_count(repo, since, until)
            if total:
                item = aggregate[canonical]
                item["solo"] += solo
                item["total"] += total
                item["repos"].append(f"{repo.name} ({solo}/{total})")
        payload = {"date": day, "input_version": version, "projects": dict(aggregate), "unmatched": unmatched}
        fd, temporary = tempfile.mkstemp(prefix=".scan-", dir=directory)
        try:
            with os.fdopen(fd, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_stage_argument(parser)
    args = parser.parse_args()
    stage = Stage.from_args(args)
    result = scan(provisional=args.provisional)
    for canonical, entry in result["projects"].items():
        path = hub(VAULT, canonical, stage)
        if path is None:
            continue
        total, solo = entry["total"], entry["solo"]
        updates = {"commits_solo_90d": solo, "commits_total_90d": total,
                   "ownership_pct_90d": round(100 * solo / total, 1), "repos_active": entry["repos"]}
        stage.write_text(path, stage.patch_frontmatter(stage.read_text(path), updates))
    print(json.dumps({"unmatched": result["unmatched"], "input_version": result["input_version"]}))


if __name__ == "__main__":
    main()
