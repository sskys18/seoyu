#!/usr/bin/env python3
"""Extract deduplicated GitHub activity in exact KST windows via gh CLI."""

import argparse
import functools
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode

KST = timezone(timedelta(hours=9))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "..", "config.json")


class ExtractionError(RuntimeError):
    pass


class SearchCapReached(ExtractionError):
    pass


def load_config():
    with open(CONFIG_PATH) as f:
        config = json.load(f)
    with open(os.environ["SEOYU_PROFILE"]) as f:
        profile = json.load(f)
    users = profile["github_users"]
    if not isinstance(users, list) or not users or not all(isinstance(user, str) and user for user in users):
        raise ExtractionError("profile github_users must be a nonempty list")
    authors = profile["git_authors"]
    if not isinstance(authors, list) or not authors or not all(isinstance(a, str) and a for a in authors):
        raise ExtractionError("profile git_authors must be a nonempty list")
    roots = profile["repo_roots"]
    if not isinstance(roots, list) or not roots or not all(isinstance(r, str) and r.startswith("/") for r in roots):
        raise ExtractionError("profile repo_roots must be a nonempty list of absolute paths")
    config["github"]["users"] = users
    config["github"]["local_git"] = {"authors": "|".join(authors), "roots": roots}
    return config


@functools.cache
def gh_token(user):
    """Each identity is queried with its own keyring token: private org work is
    visible only to a member account, never to whichever account is active."""
    try:
        result = subprocess.run(["gh", "auth", "token", "--user", user],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExtractionError(f"GitHub token lookup failed for {user}: {exc}") from exc
    token = result.stdout.strip()
    if result.returncode or not token:
        raise ExtractionError(f"No gh login for {user}; run `gh auth login` for that account: "
                              f"{result.stderr.strip()}")
    return token


# One dropped connection used to fail the whole week; the same request is retried
# after a pause. The waits span about eight minutes: the 06:00 run starts right after
# the Mac wakes and the network stayed unstable for minutes (12-01..03: every attempt
# within 90 s failed, a run an hour later succeeded). 65 s outlasts GitHub's one-minute
# search rate window.
RETRY_DELAYS = (5, 20, 65, 120, 240)
TRANSIENT = re.compile(r"EOF|timeout|TLS handshake|connection reset|connection refused|"
                       r"no such host|network is unreachable|dial tcp|broken pipe|stream error|"
                       r"HTTP 5\d\d|rate limit|temporarily", re.I)


def gh_api(endpoint, user):
    for delay in (*RETRY_DELAYS, None):
        try:
            argv = ["gh", "api", *([endpoint] if isinstance(endpoint, str) else endpoint)]
            result = subprocess.run(argv, capture_output=True, text=True,
                                    timeout=60, env={**os.environ, "GH_TOKEN": gh_token(user)})
        except subprocess.TimeoutExpired as exc:
            error, transient = str(exc), True
        except OSError as exc:
            raise ExtractionError(f"GitHub API failed: {endpoint}: {exc}") from exc
        else:
            if not result.returncode:
                try:
                    return json.loads(result.stdout)
                except ValueError as exc:
                    raise ExtractionError(f"GitHub API failed: {endpoint}: {exc}") from exc
            error = result.stderr.strip()
            transient = bool(TRANSIENT.search(error))
        if not transient or delay is None:
            raise ExtractionError(f"GitHub API failed: {endpoint}: {error}")
        time.sleep(delay)


TRAILER = re.compile(r"(?im)^(co-authored-by|signed-off-by|change-id):.*$")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)


def excerpt(text, limit, noise):
    """Readable single-paragraph prefix of an authored body, without boilerplate."""
    cleaned = " ".join(noise.sub("", text or "").split())
    return cleaned if len(cleaned) <= limit else cleaned[:limit - 3].rstrip() + "..."


def utc_text(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_window(timestamp, start, end):
    if not timestamp:
        return False
    try:
        value = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if value.tzinfo is None:
            raise ValueError("timestamp lacks timezone")
    except ValueError as exc:
        raise ExtractionError(f"Invalid GitHub timestamp: {timestamp}") from exc
    return start <= value < end


def search_items(kind, query, user):
    items = []
    seen = set()
    total = None
    page = 1
    while True:
        data = gh_api(f"search/{kind}?" + urlencode({
            "q": query, "per_page": 100, "page": page,
        }), user)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ExtractionError("Invalid search response")
        count = data.get("total_count")
        if type(count) is not int or count < 0 or data.get("incomplete_results") is not False:
            raise ExtractionError("Incomplete GitHub search response")
        if count > 1000:
            raise SearchCapReached("GitHub search 1000-result cap reached; narrow the window")
        if total is None:
            total = count
        elif count != total:
            raise ExtractionError("GitHub search changed during pagination")
        batch = data["items"]
        if len(batch) > 100 or (not batch and len(items) < total):
            raise ExtractionError("GitHub search pagination failed")
        identities = {json.dumps(item, sort_keys=True) for item in batch}
        if len(identities) != len(batch) or seen.intersection(identities):
            raise ExtractionError("GitHub search repeated results during pagination")
        seen.update(identities)
        items.extend(batch)
        if len(items) == total:
            return items
        if len(items) > total or len(batch) < 100:
            raise ExtractionError("GitHub search pagination did not match total_count")
        page += 1


def search_window(kind, template, start, end, user):
    """Search `template` with `{window}` over [start, end], halving the window while it
    holds more than GitHub's 1000 reachable results. Range bounds are inclusive, so
    callers deduplicate the shared boundary second by native identity."""
    try:
        return search_items(kind, template.format(window=f"{utc_text(start)}..{utc_text(end)}"), user)
    except SearchCapReached:
        if end - start <= timedelta(hours=1):
            raise
    middle = start + timedelta(seconds=int((end - start).total_seconds()) // 2)
    return (search_window(kind, template, start, middle, user)
            + search_window(kind, template, middle, end, user))


def list_items(endpoint, user, max_pages=None):
    items = []
    seen = set()
    page = 1
    while True:
        separator = "&" if "?" in endpoint else "?"
        batch = gh_api(f"{endpoint}{separator}per_page=100&page={page}", user)
        if not isinstance(batch, list) or len(batch) > 100:
            raise ExtractionError("Invalid GitHub list response")
        if not all(isinstance(item, dict) and "id" in item for item in batch):
            raise ExtractionError("GitHub list response lacks record IDs")
        identities = {item["id"] for item in batch}
        if len(identities) != len(batch) or seen.intersection(identities):
            raise ExtractionError("GitHub list repeated records during pagination")
        seen.update(identities)
        items.extend(batch)
        if len(batch) < 100 or (max_pages is not None and page == max_pages):
            return items
        page += 1


def repo_name(item):
    return "/".join(item.get("repository_url", "").split("/")[-2:])


def excluded(repo, exclusions):
    return repo.casefold() in exclusions or repo.split("/")[-1].casefold() in exclusions


def event_names(item, start, end):
    return [name for name, field in (("opened", "created_at"),
                                   ("merged", "merged_at"), ("closed", "closed_at"))
            if in_window(item.get(field), start, end)]


def state_for(events):
    return next(name for name in ("merged", "opened", "closed") if name in events)


COMMIT_STATS_QUERY = ("query($ids:[ID!]!){nodes(ids:$ids){... on Commit"
                      "{oid additions deletions changedFilesIfAvailable}}}")


def fetch_commit_stats(commits, user):
    """Line and file counts for every commit, 100 per GraphQL call. One REST detail call per
    commit (plus file pagination) took 17 minutes for a 780-commit week."""
    for offset in range(0, len(commits), 100):
        batch = commits[offset:offset + 100]
        data = gh_api(["graphql", "-f", f"query={COMMIT_STATS_QUERY}",
                       *[arg for c in batch for arg in ("-f", f"ids[]={c['node_id']}")]], user)
        nodes = (data.get("data") or {}).get("nodes") if isinstance(data, dict) else None
        if not isinstance(nodes, list) or len(nodes) != len(batch):
            raise ExtractionError("Incomplete commit statistics response")
        for commit, node in zip(batch, nodes):
            if (not isinstance(node, dict) or node.get("oid") != commit["sha"]
                    or not all(type(node.get(key)) is int for key in ("additions", "deletions"))):
                raise ExtractionError(f"Invalid commit statistics: {commit['repo']} {commit['sha']}")
            files = node.get("changedFilesIfAvailable")
            commit.update(insertions=node["additions"], deletions=node["deletions"],
                          files_changed=files if type(files) is int else None)
            if commit["files_changed"] is None:
                commit["files_limitation"] = "GitHub does not report the file count of very large commits."
            del commit["node_id"]


def stats_for(data):
    prs = data["pull_requests"]
    return {
        "total_commits": len(data["commits"]), "total_prs": len(prs),
        "prs_opened": sum("opened" in p["events"] for p in prs),
        "prs_merged": sum("merged" in p["events"] for p in prs),
        "prs_closed": sum("closed" in p["events"] for p in prs),
        "total_reviews": len(data["reviews_given"]), "total_issues": len(data["issues"]),
        "issues_opened": sum("opened" in i["events"] for i in data["issues"]),
        "issues_closed": sum("closed" in i["events"] for i in data["issues"]),
        "lines_added": sum(c["insertions"] for c in data["commits"]),
        "lines_removed": sum(c["deletions"] for c in data["commits"]),
        "local_commits": len(data.get("local_commits", [])),
        "repos_active": sorted({i["repo"].split("/")[-1]
                                for key in ("commits", "pull_requests", "reviews_given", "issues")
                                for i in data[key]}),
    }


def extract(config, start, end):
    users = config["github"]["users"]
    if not isinstance(users, list) or not users or not all(isinstance(u, str) and u for u in users):
        raise ExtractionError("github.users must be a nonempty list of identities")
    exclusions = {r.casefold() for r in config["github"].get("repos_exclude", [])}
    commits, prs, reviews, issues, stars = {}, {}, {}, {}, {}
    review_lists = {}
    for user in users:
        new_commits = []
        for item in search_window("commits", f"author:{user} committer-date:{{window}}",
                                  start, end, user):
            repo = item.get("repository", {}).get("full_name", "")
            timestamp = item.get("commit", {}).get("committer", {}).get("date")
            if not repo or not timestamp or not item.get("sha") or not item.get("node_id"):
                raise ExtractionError("Incomplete commit search record")
            if excluded(repo, exclusions) or not in_window(timestamp, start, end):
                continue
            sha = item["sha"]
            key = sha.casefold()
            if key in commits:
                continue
            subject, _, body = (item["commit"].get("message") or "").partition("\n")
            commits[key] = {
                "repo": repo, "sha": sha, "author": user, "node_id": item["node_id"],
                "message": subject[:120], "body": excerpt(body, 400, TRAILER),
                "timestamp": timestamp,
            }
            new_commits.append(commits[key])
        fetch_commit_stats(new_commits, user)
        for kind, qualifiers, destination in (
                ("pr", ("created", "merged", "closed"), prs),
                ("issue", ("created", "closed"), issues)):
            candidates = {}
            for qualifier in qualifiers:
                template = f"author:{user} type:{kind} {qualifier}:{{window}}"
                for item in search_window("issues", template, start, end, user):
                    repo = repo_name(item)
                    if not excluded(repo, exclusions):
                        candidates[(repo.casefold(), item["number"])] = item
            for key, item in candidates.items():
                repo, number = repo_name(item), item["number"]
                if kind == "pr":
                    if key in destination:
                        continue
                    detail = gh_api(f"repos/{repo}/pulls/{number}", user)
                    if not isinstance(detail, dict) or not all(k in detail for k in (
                            "created_at", "merged_at", "closed_at", "changed_files", "additions", "deletions")):
                        raise ExtractionError("Incomplete pull request detail")
                    timestamps = {k: detail[k] for k in ("created_at", "merged_at", "closed_at")}
                else:
                    detail = {}
                    if not all(k in item for k in ("created_at", "closed_at")):
                        raise ExtractionError("Incomplete issue search record")
                    timestamps = {k: item[k] for k in ("created_at", "closed_at")}
                events = event_names(timestamps, start, end)
                if not events:
                    continue
                record = {"repo": repo, "number": number, "title": item.get("title", "")[:120],
                          "events": events, "labels": [l["name"] for l in item.get("labels", [])],
                          **timestamps}
                if kind == "pr":
                    record.update(state=state_for(events), action="authored", author=user,
                                  body=excerpt(detail.get("body"), 600, HTML_COMMENT),
                                  files_changed=detail["changed_files"], additions=detail["additions"],
                                  deletions=detail["deletions"],
                                  reviewers=[r["login"] for r in detail.get("requested_reviewers", [])],
                                  comments_count=item.get("comments", 0))
                else:
                    record.update(action=state_for(events), timestamp=timestamps[
                        "created_at" if "opened" in events else "closed_at"])
                destination[key] = record
        query = (f"reviewed-by:{user} type:pr updated:>={utc_text(start)} "
                 f"created:<={utc_text(end)}")
        for item in search_items("issues", query, user):
            repo, number = repo_name(item), item["number"]
            if excluded(repo, exclusions):
                continue
            key = (repo.casefold(), number)
            if key not in review_lists:
                review_lists[key] = list_items(f"repos/{repo}/pulls/{number}/reviews", user)
            for review in review_lists[key]:
                if review.get("user", {}).get("login", "").casefold() != user.casefold():
                    continue
                if not in_window(review.get("submitted_at"), start, end):
                    continue
                reviews[(repo.casefold(), review["id"])] = {
                    "repo": repo, "review_id": review["id"], "pr_number": number,
                    "pr_title": item.get("title", "")[:120], "state": review.get("state", ""),
                    "body": (review.get("body") or "")[:200], "submitted_at": review["submitted_at"],
                }
        for event in list_items(f"users/{user}/events", user, max_pages=3):
            repo = event.get("repo", {}).get("name", "")
            if (event.get("type") == "WatchEvent" and not excluded(repo, exclusions)
                    and in_window(event.get("created_at"), start, end)):
                stars[(user.casefold(), event["id"])] = {"repo": repo, "timestamp": event["created_at"]}
    data = {"commits": list(commits.values()), "pull_requests": list(prs.values()),
            "reviews_given": list(reviews.values()), "issues": list(issues.values()),
            "stars": sorted({s["repo"] for s in stars.values()})}
    data.update(users=users, status="complete", incomplete_results=False,
                coverage={"activity": "complete", "commit_files": "limited" if any(c.get("files_limitation") for c in data["commits"]) else "complete", "stars": "limited",
                          "stars_limitation": "Events API retains at most 300 recent events within 90 days; historical stars are not complete.",
                          "start": start.isoformat(), "end_exclusive": end.isoformat()})
    data["local_commits"], failed = local_commits(config, start, end, set(commits))
    data["commits"], data["local_commits"], patch_coverage = dedupe_patches(
        config, data["commits"], data["local_commits"])
    data["coverage"]["patch_id"] = patch_coverage
    data["coverage"]["local_git"] = {"status": "partial" if failed else "complete", "failed_repos": failed}
    data["stats"] = stats_for(data)
    data["prs_opened"] = data["stats"]["prs_opened"]
    return data, list(stars.values())


def day_view(data, star_events, start):
    end = start + timedelta(days=1)
    day = {}
    for key, field in (("commits", "timestamp"), ("local_commits", "timestamp"), ("reviews_given", "submitted_at")):
        day[key] = [i for i in data[key] if in_window(i[field], start, end)]
    for key in ("pull_requests", "issues"):
        day[key] = []
        for item in data[key]:
            events = event_names(item, start, end)
            if events:
                record = dict(item, events=events)
                if key == "pull_requests":
                    record["state"] = state_for(events)
                else:
                    record["action"] = state_for(events)
                    record["timestamp"] = record["created_at" if "opened" in events else "closed_at"]
                day[key].append(record)
    day["stars"] = sorted({s["repo"] for s in star_events if in_window(s["timestamp"], start, end)})
    day["stats"] = stats_for(day)
    day["prs_opened"] = day["stats"]["prs_opened"]
    day["status"] = data["status"]
    day["users"] = list(data["users"])
    day["coverage"] = dict(data["coverage"], start=start.isoformat(), end_exclusive=end.isoformat())
    return day


LOCAL_SKIP = {".git", "node_modules", ".worktrees", "target", "dist", ".venv", "venv", "build", ".next"}
SEP, REC = "\x1f", "\x1e"


def local_repos(roots):
    for root in roots:
        for path, dirs, files in os.walk(root):
            if ".git" in dirs or ".git" in files:
                yield path
            depth = path[len(root):].count(os.sep)
            dirs[:] = [d for d in dirs if d not in LOCAL_SKIP] if depth < 3 else []


def dedupe_patches(config, commits, local):
    """Compare stable patch IDs only where both objects are present in the same clone.

    Unavailable objects and empty patches are retained, never guessed from subjects.
    """
    roots = config["github"]["local_git"]["roots"]
    records = commits + local
    removed, compared = set(), set()
    by_name = {}
    for row in records:
        by_name.setdefault(row["repo"].rsplit("/", 1)[-1].casefold(), []).append(row)
    for repo in sorted(local_repos(roots)):
        candidates = by_name.get(os.path.basename(repo).casefold(), [])
        if not candidates:
            continue
        seen = {}
        for row in candidates:
            sha = row["sha"]
            if sha in removed:
                continue
            try:
                diff = subprocess.run(
                    ["git", "-C", repo, "diff-tree", "--root", "--no-commit-id", "-p",
                     "--no-ext-diff", "--no-renames", sha],
                    capture_output=True, timeout=120)
                if diff.returncode or not diff.stdout:
                    continue
                patch = subprocess.run(["git", "patch-id", "--stable"], input=diff.stdout,
                                       capture_output=True, timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                continue
            fields = patch.stdout.split()
            if patch.returncode or len(fields) != 2:
                continue
            compared.add(sha)
            patch_id = fields[0]
            if patch_id in seen:
                removed.add(sha)
            else:
                seen[patch_id] = sha
    return ([row for row in commits if row["sha"] not in removed],
            [row for row in local if row["sha"] not in removed],
            {"status": "complete" if len(compared) == len(records) else "partial",
             "compared": len(compared), "unavailable": len(records) - len(compared),
             "scope": "objects present in the same local clone with matching repository name"})


def local_commits(config, start, end, known):
    """Own commits in local clones that GitHub search does not return: other branches, unlinked
    author emails, never-pushed work. A repository whose log cannot be read is reported, not skipped."""
    setting = config["github"]["local_git"]
    home = os.path.expanduser("~")
    roots = setting["roots"]
    found, failed = {}, []
    fmt = SEP.join(["%H", "%cI", "%S", "%s", "%b"]) + REC  # committer date, like GitHub search
    for repo in sorted(local_repos(roots)):
        name = os.path.relpath(repo, home)
        run = lambda *a: subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True,
                                        errors="replace", timeout=120)
        log = run("log", "--all", "--no-merges", "--regexp-ignore-case", "--extended-regexp",
                  f"--author={setting['authors']}", f"--since={start.isoformat()}",
                  f"--until={end.isoformat()}", f"--format={REC}{fmt}", "--numstat")
        if log.returncode:
            failed.append(name)
            continue
        parts = log.stdout.split(REC)
        unpushed = None
        for fields, numstat in zip(parts[1::2], parts[2::2]):
            fields = fields.split(SEP)
            if len(fields) != 5 or fields[0] in known or fields[0] in found:
                continue
            sha, at, ref, subject, body = fields
            if not in_window(at, start, end):
                continue
            if unpushed is None:
                unpushed = set(run("rev-list", "--all", "--not", "--remotes").stdout.split())
            rows = [line.split("\t") for line in numstat.strip().splitlines() if line.count("\t") >= 2]
            found[sha] = {"repo": name, "sha": sha, "message": subject, "body": excerpt(body, 400, TRAILER),
                          "timestamp": at, "ref": ref, "pushed": sha not in unpushed, "source": "local",
                          "insertions": sum(int(a) for a, _d, _f in rows if a.isdigit()),
                          "deletions": sum(int(d) for _a, d, _f in rows if d.isdigit()),
                          "files_changed": len(rows)}
    return list(found.values()), failed


def main():
    parser = argparse.ArgumentParser(description="Extract GitHub activity")
    parser.add_argument("--date", required=True, help="YYMMDD date (KST)")
    parser.add_argument("--week", action="store_true", help="7-day range ending on date")
    args = parser.parse_args()
    try:
        if len(args.date) != 6 or not args.date.isdigit():
            raise ExtractionError("--date must be YYMMDD")
        target = datetime.strptime(f"20{args.date}", "%Y%m%d").replace(tzinfo=KST)
        start = target - timedelta(days=6 if args.week else 0)
        end = target + timedelta(days=1)
        output, star_events = extract(load_config(), start, end)
        output["date"] = target.strftime("%Y-%m-%d")
        if args.week:
            output["days"] = {(start + timedelta(days=i)).strftime("%Y-%m-%d"):
                              day_view(output, star_events, start + timedelta(days=i))
                              for i in range(7)}
    except (ExtractionError, KeyError, TypeError, ValueError, OSError) as exc:
        json.dump({"status": "error", "coverage": {"activity": "error", "stars": "error"},
                   "error": str(exc)}, sys.stdout, indent=2, ensure_ascii=False)
        print()
        return 1
    json.dump(output, sys.stdout, indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
