#!/usr/bin/env python3
"""Repo policy checks run from git hooks (ops/hooks/commit-msg, ops/hooks/pre-push).

commit-msg <msgfile>: checks the staged diff.
range <base> <head>: checks commit messages and patches in a fetched commit range.
  - leak: evidence/, docs/handoff.md, .env, session/token files and secret-looking
    strings must never be committed.
pre-push: checks pushed commits and runs their changed test files.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())

LEAK_PATHS = [
    re.compile(r"(^|/)evidence/"),
    re.compile(r"(^|/)docs/handoff\.md$"),
    re.compile(r"(^|/)\.env(\.|$)"),
    re.compile(r"\.session$|(^|/)\.bot_token$|webhooks.*\.json$"),
]
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
    r"|xox[abposr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35})\b"
    r"|\b\d{8,10}:AA[0-9A-Za-z_-]{30,}\b"
)
COMMIT_OID = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
TEST_FILE = re.compile(r"(^|/)tests?/|\.test\.(js|mjs|ts)$|(^|/)test_[^/]+\.py$")


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, cwd=ROOT)


def changed(diff_args: tuple[str, ...] = ("--cached",)) -> list[tuple[str, str]]:
    out = git("diff", "--name-status", "--no-renames", "-z", *diff_args)
    parts = [p for p in out.split("\0") if p]
    return [(parts[i], parts[i + 1]) for i in range(0, len(parts), 2)]


def added_lines(path: str, diff_args: tuple[str, ...] = ("--cached",)) -> list[str]:
    diff = git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "-U0", *diff_args, "--", path)
    return [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")]


def check_commit(message: str, diff_args: tuple[str, ...] = ("--cached",)) -> list[str]:
    errors = []
    text = "\n".join(line for line in message.splitlines() if not line.startswith("#")).strip()
    subject = text.partition("\n")[0]
    if not re.fullmatch(r"[a-z][a-z0-9-]*(?:\([^\n()]+\))?!?: \S.*", subject):
        errors.append("use a conventional commit subject: type(scope): summary")
    if len(subject) > 72:
        errors.append("commit subject exceeds 72 characters (aim for 50)")
    if chr(0x2014) in text or any(0x1F300 <= ord(c) <= 0x1FAFF for c in text):
        errors.append("remove em dashes and emoji from the commit message")
    if re.search(r"(?im)^(?:co-authored-by:|generated (?:by|with))\s*.*\b(?:claude|codex|copilot|chatgpt|openai|gjc)\b", text):
        errors.append("remove AI attribution from the commit message")
    leaks: list[str] = []
    for status, path in changed(diff_args):
        if status != "D" and any(r.search(path) for r in LEAK_PATHS):
            leaks.append(f"{path}: private file (evidence, handoff, env, session or token)")
            continue
        if status != "D":
            for line in added_lines(path, diff_args):
                if SECRET.search(line):
                    leaks.append(f"{path}: secret-looking string added")
                    break
    errors.extend(f"leak  {x}" for x in leaks)
    return errors


def check_range(base: str, head: str) -> list[str]:
    if not COMMIT_OID.fullmatch(base) or not COMMIT_OID.fullmatch(head):
        return ["invalid commit range: base and head must be full commit IDs"]
    try:
        resolved = [git("rev-parse", "--verify", f"{oid}^{{commit}}").strip() for oid in (base, head)]
        if [oid.lower() for oid in resolved] != [base.lower(), head.lower()]:
            return ["invalid commit range: base and head must identify commits"]
        git("merge-base", base, head)
        commits = git("rev-list", "--reverse", "--topo-order", f"{base}..{head}").splitlines()
    except subprocess.CalledProcessError:
        return ["invalid commit range: commits must exist and share history"]

    errors = []
    for commit in commits:
        try:
            parent = git("rev-parse", "--verify", f"{commit}^1").strip()
            message = git("show", "-s", "--format=%B", commit)
        except subprocess.CalledProcessError:
            errors.append(f"{commit[:12]}: cannot inspect commit")
            continue
        errors.extend(f"{commit[:12]}: {error}" for error in check_commit(message, (parent, commit)))
    return errors


def changed_tests(ranges: list[str]) -> list[str]:
    files: set[str] = set()
    for r in ranges:
        files.update(p for p in git("diff", "--name-only", "--diff-filter=AM", "-z", r).split("\0") if p)
    return sorted(f for f in files if (ROOT / f).exists() and TEST_FILE.search(f) and re.search(r"\.(py|js|mjs|ts)$", f))


def run_tests(files: list[str]) -> int:
    venv = ROOT / "evidence/test-venv/bin"
    env = {**__import__("os").environ, "PATH": f"{venv}:{__import__('os').environ['PATH']}"}
    py = [f for f in files if f.endswith(".py")]
    js = [f for f in files if f.endswith((".js", ".mjs")) and not f.startswith("mac/gjc-extensions/")]
    bun = [f for f in files if f.endswith(".ts")]
    rc = 0
    if py:
        if not (venv / "python").exists():
            print("pre-push: evidence/test-venv missing; see docs/system/README.md", file=sys.stderr)
            return 1
        rc |= subprocess.call([str(venv / "python"), "-m", "pytest", "-q", *py], cwd=ROOT, env=env)
    for f in js:
        rc |= subprocess.call(["node", "--test", f], cwd=ROOT, env=env)
    if bun:
        rc |= subprocess.call(["bun", "test", *[f"./{f}" for f in bun]], cwd=ROOT, env=env)
    return rc


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: policy.py commit-msg <msgfile> | pre-push | range <base> <head>", file=sys.stderr)
        return 2
    mode = sys.argv[1]
    if mode == "commit-msg":
        if len(sys.argv) != 3:
            print("usage: policy.py commit-msg <msgfile>", file=sys.stderr)
            return 2
        message = Path(sys.argv[2]).read_text()
        errors = check_commit(message)
        from docs_sync import check
        errors.extend(check())
        for e in errors:
            print(f"policy: {e}", file=sys.stderr)
        return 1 if errors else 0
    if mode == "range":
        if len(sys.argv) != 4:
            print("usage: policy.py range <base> <head>", file=sys.stderr)
            return 2
        errors = check_range(sys.argv[2], sys.argv[3])
        for e in errors:
            print(f"policy: {e}", file=sys.stderr)
        return 1 if errors else 0
    if mode == "pre-push":
        ranges = []
        errors = []
        for line in sys.stdin:
            fields = line.split()
            if len(fields) != 4:
                print("pre-push: invalid ref update", file=sys.stderr)
                return 1
            _, local_sha, _, remote_sha = fields
            if set(local_sha) == {"0"}:
                continue
            try:
                base = remote_sha if set(remote_sha) != {"0"} else git("merge-base", local_sha, "origin/main").strip()
            except subprocess.CalledProcessError:
                print("pre-push: cannot find origin/main merge base", file=sys.stderr)
                return 1
            ranges.append(f"{base}..{local_sha}")
            errors.extend(check_range(base, local_sha))
        for e in errors:
            print(f"policy: {e}", file=sys.stderr)
        if errors:
            return 1
        files = changed_tests(ranges)
        if not files:
            return 0
        print(f"pre-push: running {len(files)} changed test file(s)", file=sys.stderr)
        return run_tests(files)
    raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    sys.exit(main())
