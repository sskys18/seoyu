"""Mock-only contracts for GitHub extraction. No network calls."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from datetime import datetime, timedelta
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

SPEC = importlib.util.spec_from_file_location(
    "extract_github", Path(__file__).resolve().parents[1] / "scripts" / "extract_github.py")
PROFILE_DIR = tempfile.TemporaryDirectory(prefix="daily-github-profile-")
PROFILE_PATH = Path(PROFILE_DIR.name) / "profile.json"
PROFILE_PATH.write_text(json.dumps({"github_users": ["ExampleUser", "ExampleOrg"]}), encoding="utf-8")
os.environ["SEOYU_PROFILE"] = str(PROFILE_PATH)
github = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(github)
START = datetime(2026, 10, 13, tzinfo=github.KST)
END = START + timedelta(days=1)
CONFIG = {"github": {"users": ["ExampleUser", "ExampleOrg"],
                     "repos_exclude": [],
                     "local_git": {"roots": ["/nonexistent-daily-test-root"], "authors": "ExampleUser"}}}


def response(items):
    return {"items": items, "total_count": len(items), "incomplete_results": False}


def pr(number=1, created="2026-10-12T15:00:00Z", merged="2026-10-13T14:59:59Z"):
    return {"repository_url": "https://api.github.com/repos/org/repo", "number": number,
            "title": "PR", "created_at": created, "merged_at": merged,
            "closed_at": merged, "updated_at": "2026-10-20T00:00:00Z",
            "changed_files": 2, "additions": 3, "deletions": 1}


def commit(index):
    return {"sha": f"{index:040x}", "node_id": f"N{index:040x}", "repository": {"full_name": "org/repo"},
            "commit": {"message": "change", "committer": {"date": "2026-10-13T00:00:00Z"}}}


def graphql(argv, additions=1, deletions=0, files=1):
    """Stats response for a commit-stats GraphQL call; node ids are 'N' + sha."""
    ids = [arg.split("=", 1)[1] for arg in argv if arg.startswith("ids[]=")]
    return {"data": {"nodes": [{"oid": node[1:], "additions": additions, "deletions": deletions,
                                "changedFilesIfAvailable": files} for node in ids]}}


def is_graphql(endpoint):
    return isinstance(endpoint, list) and endpoint[0] == "graphql"


class ExtractionTests(unittest.TestCase):
    def test_profile_supplies_github_users_and_local_git(self):
        config = github.load_config()
        self.assertEqual(config["github"]["users"], ["ExampleUser", "ExampleOrg"])
        profile = json.loads(Path(os.environ["SEOYU_PROFILE"]).read_text())
        self.assertEqual(config["github"]["local_git"], {"authors": "|".join(profile["git_authors"]), "roots": profile["repo_roots"]})
        shipped = json.loads(Path(github.CONFIG_PATH).read_text())["github"]
        self.assertNotIn("users", shipped)
        self.assertNotIn("local_git", shipped)

    def test_same_sha_across_repositories_and_accounts_is_one_commit(self):
        first = commit(1)
        second = commit(1)
        second["repository"] = {"full_name": "fork/repo"}
        def api(endpoint, user):
            if is_graphql(endpoint):
                return graphql(endpoint)
            if endpoint.startswith("search/"):
                return response([first, second] if endpoint.startswith("search/commits") else [])
            return []
        with patch.object(github, "gh_api", side_effect=api):
            data, _ = github.extract(CONFIG, START, END)
        self.assertEqual(len(data["commits"]), 1)
        self.assertEqual(data["stats"]["total_commits"], 1)

    def test_stable_patch_dedupe_keeps_equal_subject_distinct_changes(self):
        import shutil, tempfile
        root = Path(tempfile.mkdtemp(prefix="patch-git-", dir=Path(__file__).resolve().parents[4] / ".gjc"))
        self.addCleanup(shutil.rmtree, root)
        repo = root / "repo"
        repo.mkdir()
        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        git("-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "base")
        base = git("rev-parse", "HEAD")
        shas = []
        for content, author in (("one\n", "one"), ("one\n", "two"), ("two\n", "three")):
            git("reset", "--hard", base)
            (repo / "file").write_text(content)
            git("add", "file")
            git("-c", f"user.name={author}", "-c", "user.email=test@example.com", "commit", "-qm", "same subject")
            shas.append(git("rev-parse", "HEAD"))
        rows = [{"repo": "org/repo", "sha": sha, "message": "same subject"} for sha in shas]
        rows.append({"repo": "org/repo", "sha": "f" * 40, "message": "same subject"})
        config = {"github": {"local_git": {"roots": [str(root)]}}}
        remote, local, coverage = github.dedupe_patches(config, rows[:2], rows[2:])
        self.assertEqual([row["sha"] for row in remote + local], [shas[0], shas[2], "f" * 40])
        self.assertEqual(coverage["status"], "partial")
        self.assertEqual(coverage["unavailable"], 1)

    def test_local_commits_add_own_unsearched_commits_once(self):
        import shutil, tempfile
        root = Path(tempfile.mkdtemp(prefix="local-git-", dir=Path(__file__).resolve().parents[4] / ".gjc"))
        self.addCleanup(shutil.rmtree, root)
        repo = root / "tool"
        repo.mkdir()
        git = lambda *a, **env: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                                               env={**os.environ, **env})
        git("init", "-q")
        # committer dates ascend along history, as rebases and new commits keep them
        for name, email, text, when in (("ExampleUser", "a@b.c", "too early", "2026-10-12T10:00:00+09:00"),
                                        ("ExampleUser", "a@b.c", "mine", "2026-10-13T10:00:00+09:00"),
                                        ("other", "o@b.c", "theirs", "2026-10-13T11:00:00+09:00")):
            (repo / "f").write_text(text + "\n")
            git("add", "f")
            git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-qm", text,
                GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
        config = {"github": {"local_git": {"roots": [str(root)], "authors": "ExampleUser"}}}
        start = github.datetime(2026, 10, 13, tzinfo=github.KST)
        rows, failed = github.local_commits(config, start, start + github.timedelta(days=1), set())
        self.assertEqual(failed, [])
        self.assertEqual([(r["message"], r["pushed"], r["files_changed"]) for r in rows], [("mine", False, 1)])
        known = {rows[0]["sha"]}
        self.assertEqual(github.local_commits(config, start, start + github.timedelta(days=1), known)[0], [])

    def test_search_101_items_paginates(self):
        items = [pr(i) for i in range(101)]
        with patch.object(github, "gh_api", side_effect=[
                dict(response(items[:100]), total_count=101),
                dict(response(items[100:]), total_count=101)]) as api:
            self.assertEqual(github.search_items("issues", "type:pr", "ExampleUser"), items)
        self.assertIn("page=2", api.call_args_list[1].args[0])

    def test_review_list_101_items_paginates(self):
        reviews = [{"id": i} for i in range(101)]
        with patch.object(github, "gh_api", side_effect=[reviews[:100], reviews[100:]]) as api:
            self.assertEqual(github.list_items("repos/org/repo/pulls/1/reviews", "ExampleUser"), reviews)
        self.assertIn("page=2", api.call_args_list[1].args[0])

    def test_search_rejects_incomplete_cap_missing_and_changed_pages(self):
        cases = [dict(response([]), incomplete_results=True),
                 dict(response([]), total_count=1001),
                 {"items": [], "total_count": 0},
                 dict(response([]), total_count=1)]
        for data in cases:
            with self.subTest(data=data), patch.object(github, "gh_api", return_value=data):
                with self.assertRaises(github.ExtractionError):
                    github.search_items("issues", "type:pr", "ExampleUser")
        with patch.object(github, "gh_api", side_effect=[
                dict(response([pr(i) for i in range(100)]), total_count=101),
                dict(response([pr(101)]), total_count=102)]):
            with self.assertRaises(github.ExtractionError):
                github.search_items("issues", "type:pr", "ExampleUser")

    def test_each_identity_queries_with_its_own_token(self):
        github.gh_token.cache_clear()
        tokens = {"ExampleUser": "tok-a", "ExampleOrg": "tok-b"}
        seen = []
        def run(argv, **kwargs):
            if argv[:3] == ["gh", "auth", "token"]:
                return subprocess.CompletedProcess(argv, 0, tokens[argv[-1]] + "\n", "")
            seen.append(kwargs["env"]["GH_TOKEN"])
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        with patch.object(github.subprocess, "run", side_effect=run):
            github.gh_api("user", "ExampleUser")
            github.gh_api("user", "ExampleOrg")
        self.assertEqual(seen, ["tok-a", "tok-b"])
        github.gh_token.cache_clear()
        with patch.object(github.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "no account")):
            with self.assertRaises(github.ExtractionError):
                github.gh_api("user", "ExampleOrg")
        github.gh_token.cache_clear()

    def test_extract_routes_every_call_through_the_owning_identity(self):
        calls = []
        def api(endpoint, user):
            calls.append((endpoint, user))
            if is_graphql(endpoint):
                return graphql(endpoint)
            if endpoint.startswith("search/"):
                query = parse_qs(urlsplit(endpoint).query)["q"][0]
                hit = query.startswith(f"author:{user} ")
                if endpoint.startswith("search/commits"):
                    return response([commit(len(user))] if hit else [])
                return response([pr()] if hit and "type:pr" in query else [])
            if "/pulls/" in endpoint:
                return pr()
            return []
        with patch.object(github, "gh_api", side_effect=api):
            data, _ = github.extract(CONFIG, START, END)
        self.assertEqual(len(data["commits"]), 2)
        for endpoint, user in calls:
            if is_graphql(endpoint) and f"ids[]=N{len('ExampleOrg'):040x}" in endpoint:
                self.assertEqual(user, "ExampleOrg")
            if isinstance(endpoint, str) and endpoint.startswith("users/"):
                self.assertEqual(endpoint, f"users/{user}/events?per_page=100&page=1")

    def test_transient_failures_retry_and_permanent_ones_do_not(self):
        patch.object(github, "gh_token", return_value="tok").start()
        sleep = patch.object(github.time, "sleep").start()
        self.addCleanup(patch.stopall)
        flaky = [subprocess.CompletedProcess([], 1, "", 'Get "https://api.github.com/x": unexpected EOF'),
                 subprocess.TimeoutExpired("gh", 60),
                 subprocess.CompletedProcess([], 0, '{"ok": 1}', "")]
        with patch.object(github.subprocess, "run", side_effect=flaky) as run:
            self.assertEqual(github.gh_api("endpoint", "ExampleUser"), {"ok": 1})
        self.assertEqual(run.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], list(github.RETRY_DELAYS[:2]))
        sleep.reset_mock()
        with patch.object(github.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "gh: Not Found (HTTP 404)")) as run:
            with self.assertRaises(github.ExtractionError):
                github.gh_api("endpoint", "ExampleUser")
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()
        with patch.object(github.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "API rate limit exceeded")) as run:
            with self.assertRaises(github.ExtractionError):
                github.gh_api("endpoint", "ExampleUser")
        self.assertEqual(run.call_count, len(github.RETRY_DELAYS) + 1)

    def test_capped_search_window_is_halved_until_each_half_fits(self):
        windows = []
        def search(kind, query, user):
            window = query.split("committer-date:")[1]
            windows.append(window)
            if window == "2026-10-12T15:00:00Z..2026-10-13T15:00:00Z":
                raise github.SearchCapReached("cap")
            return [window]
        with patch.object(github, "search_items", side_effect=search):
            found = github.search_window("commits", "author:u committer-date:{window}",
                                         START, END, "u")
        self.assertEqual(found, ["2026-10-12T15:00:00Z..2026-10-13T03:00:00Z",
                                 "2026-10-13T03:00:00Z..2026-10-13T15:00:00Z"])
        with patch.object(github, "search_items", side_effect=github.SearchCapReached("cap")):
            with self.assertRaises(github.SearchCapReached):
                github.search_window("commits", "q {window}", START, END, "u")

    def test_commit_and_pr_bodies_are_kept_without_boilerplate(self):
        item = commit(1)
        item["commit"]["message"] = ("fix(api): retry\n\nThe gateway drops idle sockets.\n\n"
                                     "Co-authored-by: Bot <b@x>")
        detail = dict(pr(), body="<!-- template -->\nAdds   retries\nfor the gateway.")
        def api(endpoint, user):
            if is_graphql(endpoint):
                return graphql(endpoint)
            if endpoint.startswith("search/commits"):
                return response([item] if user == "ExampleUser" else [])
            if is_graphql(endpoint):
                return graphql(endpoint)
            if endpoint.startswith("search/"):
                query = parse_qs(urlsplit(endpoint).query)["q"][0]
                return response([pr()] if user == "ExampleUser" and "type:pr" in query
                                and "reviewed-by:" not in query else [])
            if "/pulls/" in endpoint:
                return detail
            return []
        with patch.object(github, "gh_api", side_effect=api):
            data, _ = github.extract(CONFIG, START, END)
        self.assertEqual(data["commits"][0]["message"], "fix(api): retry")
        self.assertEqual(data["commits"][0]["body"], "The gateway drops idle sockets.")
        self.assertEqual(data["commits"][0]["author"], "ExampleUser")
        self.assertEqual(data["pull_requests"][0]["body"], "Adds retries for the gateway.")
        self.assertEqual(github.excerpt("x" * 50, 10, github.TRAILER), "xxxxxxx...")

    def test_failed_second_page_and_api_errors_are_not_empty_success(self):
        with patch.object(github, "gh_api", side_effect=[
                [{"id": i} for i in range(100)], github.ExtractionError("page failed")]):
            with self.assertRaises(github.ExtractionError):
                github.list_items("reviews", "ExampleUser")
        patch.object(github, "gh_token", return_value="tok").start()
        patch.object(github.time, "sleep").start()
        self.addCleanup(patch.stopall)
        for result in (subprocess.CompletedProcess([], 1, "", "denied"),
                       subprocess.CompletedProcess([], 0, "invalid json", "")):
            with patch.object(github.subprocess, "run", return_value=result):
                with self.assertRaises(github.ExtractionError):
                    github.gh_api("endpoint", "ExampleUser")
        with patch.object(github.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 60)):
            with self.assertRaises(github.ExtractionError):
                github.gh_api("endpoint", "ExampleUser")

    def test_repeated_pages_fail_and_stars_retention_is_bounded(self):
        rows = [{"id": i} for i in range(100)]
        with patch.object(github, "gh_api", side_effect=[rows, rows]):
            with self.assertRaises(github.ExtractionError):
                github.list_items("reviews", "ExampleUser")
        items = [pr(i) for i in range(100)]
        page = dict(response(items), total_count=200)
        with patch.object(github, "gh_api", side_effect=[page, page]):
            with self.assertRaises(github.ExtractionError):
                github.search_items("issues", "type:pr", "ExampleUser")
        with patch.object(github, "gh_api", side_effect=[
                [{"id": i} for i in range(100)],
                [{"id": i} for i in range(100, 200)],
                [{"id": i} for i in range(200, 300)]]) as api:
            self.assertEqual(len(github.list_items("users/u/events", "ExampleUser", max_pages=3)), 300)
        self.assertEqual(api.call_count, 3)

    def test_exact_kst_half_open_edges(self):
        self.assertEqual(github.utc_text(START), "2026-10-12T15:00:00Z")
        self.assertTrue(github.in_window("2026-10-12T15:00:00Z", START, END))
        self.assertTrue(github.in_window("2026-10-13T14:59:59.999999Z", START, END))
        self.assertFalse(github.in_window("2026-10-12T14:59:59Z", START, END))
        self.assertFalse(github.in_window("2026-10-13T15:00:00Z", START, END))
        with self.assertRaises(github.ExtractionError):
            github.in_window("2026-10-13T00:00:00", START, END)

    def test_edited_after_merge_two_identities_and_actual_events(self):
        queries = []
        item = pr()
        def api(endpoint, user):
            if is_graphql(endpoint):
                return graphql(endpoint)
            if endpoint.startswith("search/"):
                query = parse_qs(urlsplit(endpoint).query)["q"][0]
                queries.append(query)
                return response([item] if "type:pr" in query and "reviewed-by:" not in query else [])
            if endpoint.startswith("repos/org/repo/pulls/"):
                return item
            return []
        with patch.object(github, "gh_api", side_effect=api):
            data, _ = github.extract(CONFIG, START, END)
        self.assertEqual(len(data["pull_requests"]), 1)
        self.assertEqual(data["pull_requests"][0]["events"], ["opened", "merged", "closed"])
        self.assertEqual(data["pull_requests"][0]["state"], "merged")
        self.assertEqual(data["stats"]["prs_opened"], 1)
        self.assertEqual(data["stats"]["prs_merged"], 1)
        self.assertEqual(data["stats"]["prs_closed"], 1)
        authored = [q for q in queries if "author:" in q and "type:pr" in q]
        self.assertTrue(any("merged:2026-10-12T15:00:00Z..2026-10-13T15:00:00Z" in q for q in authored))
        self.assertFalse(any("updated:" in q for q in authored))
        review_queries = [q for q in queries if "reviewed-by:" in q]
        self.assertTrue(all("updated:>=2026-10-12T15:00:00Z" in q for q in review_queries))
        self.assertTrue(all("created:<=2026-10-13T15:00:00Z" in q for q in review_queries))
        self.assertFalse(any("updated:<" in q or "updated:2026" in q for q in review_queries))

    def test_101_reviews_actual_time_author_and_id_dedup(self):
        rows = [{"id": i, "user": {"login": "ExampleUser"},
                 "submitted_at": "2026-10-13T00:00:00Z"} for i in range(101)]
        rows[0]["submitted_at"] = "2026-10-13T15:00:00Z"
        rows[1]["user"]["login"] = "other"
        rows[2]["user"]["login"] = "ExampleOrg"
        def api(endpoint, user):
            if is_graphql(endpoint):
                return graphql(endpoint)
            if endpoint.startswith("search/"):
                query = parse_qs(urlsplit(endpoint).query)["q"][0]
                return response([pr()] if "reviewed-by:" in query else [])
            if "/reviews?" in endpoint:
                return rows[:100] if parse_qs(urlsplit(endpoint).query)["page"] == ["1"] else rows[100:]
            return []
        with patch.object(github, "gh_api", side_effect=api):
            data, _ = github.extract(CONFIG, START, END)
        self.assertEqual(data["stats"]["total_reviews"], 99)
        self.assertEqual(len({r["review_id"] for r in data["reviews_given"]}), 99)

    def test_all_51_commits_get_stats_and_full_sha_dedup(self):
        details = []
        def api(endpoint, user):
            if is_graphql(endpoint):
                details.append(endpoint)
                return graphql(endpoint, additions=2, deletions=1)
            if endpoint.startswith("search/"):
                return response([commit(i) for i in range(51)] if endpoint.startswith("search/commits") else [])
            return []
        with patch.object(github, "gh_api", side_effect=api):
            data, _ = github.extract(CONFIG, START, END)
        # one batched call per identity's new commits, not one call per commit
        self.assertEqual(len(details), 1)
        self.assertEqual(len(data["commits"]), 51)
        self.assertEqual(data["stats"]["lines_added"], 102)
        self.assertEqual(data["stats"]["lines_removed"], 51)
        self.assertTrue(all(len(c["sha"]) == 40 and c["files_changed"] == 1 for c in data["commits"]))

    def test_commit_stats_batch_100_per_call_and_reject_mismatches(self):
        commits = [{"repo": "org/repo", "sha": f"{i:040x}", "node_id": f"N{i:040x}"} for i in range(150)]
        with patch.object(github, "gh_api", side_effect=lambda argv, user: graphql(argv, 3, 2, 4)) as api:
            github.fetch_commit_stats(commits, "ExampleUser")
        self.assertEqual([sum(a.startswith("ids[]=") for a in c.args[0]) for c in api.call_args_list], [100, 50])
        self.assertTrue(all((c["insertions"], c["deletions"], c["files_changed"]) == (3, 2, 4)
                            and "node_id" not in c for c in commits))
        for broken in ({"data": {"nodes": []}}, {"errors": [{"message": "x"}]},
                       {"data": {"nodes": [{"oid": "f" * 40, "additions": 1, "deletions": 0}]}},
                       {"data": {"nodes": [{"oid": "0" * 40, "additions": None, "deletions": 0}]}}):
            fresh = [{"repo": "org/repo", "sha": "0" * 40, "node_id": "N" + "0" * 40}]
            with self.subTest(response=broken), patch.object(github, "gh_api", return_value=broken):
                with self.assertRaises(github.ExtractionError):
                    github.fetch_commit_stats(fresh, "ExampleUser")

    def test_unreported_file_count_is_explicit_without_discarding_line_stats(self):
        commits = [{"repo": "org/repo", "sha": "a" * 40, "node_id": "N" + "a" * 40}]
        with patch.object(github, "gh_api", return_value=graphql(["ids[]=N" + "a" * 40], 9000, 2, None)):
            github.fetch_commit_stats(commits, "ExampleUser")
        self.assertIsNone(commits[0]["files_changed"])
        self.assertIn("file count", commits[0]["files_limitation"])
        self.assertEqual((commits[0]["insertions"], commits[0]["deletions"]), (9000, 2))

    def test_exclusions_empty_success_and_stars_limited(self):
        config = {"github": dict(CONFIG["github"], repos_exclude=["ORG/REPO"])}
        def api(endpoint, user):
            if is_graphql(endpoint):
                return graphql(endpoint)
            if endpoint.startswith("search/"):
                return response([commit(1)] if endpoint.startswith("search/commits") else [pr()])
            if endpoint.startswith("users/"):
                return [{"id": "1", "type": "WatchEvent", "repo": {"name": "org/repo"},
                         "created_at": "2026-10-13T00:00:00Z"}]
            self.fail("Excluded repository detail must not be requested")
        with patch.object(github, "gh_api", side_effect=api):
            data, _ = github.extract(config, START, END)
        self.assertEqual(data["status"], "complete")
        self.assertEqual(data["commits"], [])
        self.assertEqual(data["stars"], [])
        self.assertEqual(data["coverage"]["stars"], "limited")
        self.assertTrue(github.excluded("org/repo", {"repo"}))

    def test_week_fetches_once_and_daily_events_reuse(self):
        start = START - timedelta(days=6)
        def api(endpoint, user):
            if is_graphql(endpoint):
                return graphql(endpoint)
            if endpoint.startswith("search/"):
                query = parse_qs(urlsplit(endpoint).query)["q"][0]
                return response([pr(created="2026-10-06T15:00:00Z")] if "type:pr" in query and "reviewed-by:" not in query else [])
            if endpoint.startswith("repos/"):
                return pr(created="2026-10-06T15:00:00Z")
            return []
        with patch.object(github, "gh_api", side_effect=api):
            data, events = github.extract(CONFIG, start, END)
        with patch.object(github, "extract", return_value=(data, events)) as extract, patch.object(
                github, "load_config", return_value=CONFIG), patch.object(
                github.sys, "argv", ["extract", "--date", "261013", "--week"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(github.main(), 0)
        extract.assert_called_once_with(CONFIG, start, END)
        output = json.loads(out.getvalue())
        self.assertEqual(len(output["days"]), 7)
        self.assertEqual(output["days"]["2026-10-07"]["stats"]["prs_opened"], 1)
        self.assertEqual(output["days"]["2026-10-13"]["stats"]["prs_merged"], 1)
        self.assertEqual(output["days"]["2026-10-13"]["stats"]["prs_opened"], 0)

    def test_main_failure_status_and_nonzero(self):
        with patch.object(github, "load_config", return_value=CONFIG), patch.object(
                github, "extract", side_effect=github.ExtractionError("incomplete search")), patch.object(
                github.sys, "argv", ["extract", "--date", "261013"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(github.main(), 1)
        output = json.loads(out.getvalue())
        self.assertEqual(output["status"], "error")
        self.assertNotIn("commits", output)


if __name__ == "__main__":
    unittest.main()
