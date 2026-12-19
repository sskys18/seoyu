"""ops/hooks/policy.py commit-msg checks, exercised in a scratch git repo."""
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRATCH = REPO / "evidence/test-evidence/policy-hooks"


@pytest.fixture
def repo():
    shutil.rmtree(SCRATCH, ignore_errors=True)
    SCRATCH.mkdir(parents=True)
    run = lambda *a: subprocess.run(a, cwd=SCRATCH, check=True, capture_output=True, text=True)
    run("git", "init", "-q", "-b", "main")
    run("git", "config", "user.email", "t@t")
    run("git", "config", "user.name", "t")
    (SCRATCH / "tests").mkdir()
    (SCRATCH / "tests/a.test.js").write_text("it('a', () => {})\n")
    (SCRATCH / "tests/test_b.py").write_text("def test_b():\n    pass\n")
    run("git", "add", ".")
    run("git", "commit", "-q", "-m", "init", "--no-verify")
    yield SCRATCH
    shutil.rmtree(SCRATCH, ignore_errors=True)


def commit_check(repo: Path, message: str) -> subprocess.CompletedProcess:
    msg = repo / ".git/MSG"
    msg.write_text(message)
    return subprocess.run(
        ["python3", str(REPO / "ops/hooks/policy.py"), "commit-msg", str(msg)],
        cwd=repo, capture_output=True, text=True,
    )


def stage(repo: Path, path: str, content: str | None):
    p = repo / path
    if content is None:
        subprocess.run(["git", "rm", "-q", path], cwd=repo, check=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    subprocess.run(["git", "add", "-f", path], cwd=repo, check=True)


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def commit(repo: Path, message: str) -> str:
    subprocess.run(["git", "commit", "-q", "--no-verify", "-m", message], cwd=repo, check=True)
    return git(repo, "rev-parse", "HEAD")


def range_check(repo: Path, base: str, head: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", str(REPO / "ops/hooks/policy.py"), "range", base, head],
        cwd=repo, capture_output=True, text=True,
    )


def test_plain_change_passes(repo):
    stage(repo, "src/x.py", "x = 1\n")
    assert commit_check(repo, "feat: x\n").returncode == 0


def test_docs_must_be_staged_with_behavior(repo):
    page = "docs/system/operations.md"
    original = "Covers: mac/ ops/\n\nRun the command once.\n"
    stage(repo, page, original)
    stage(repo, "mac/tool.py", "x = 1\n")
    commit(repo, "feat: initial command")
    stage(repo, "mac/tool.py", "x = 2\n")
    (repo / page).write_text(original + "The command now runs twice.\n")
    assert page in commit_check(repo, "fix: run twice").stderr
    stage(repo, page, original + "Updated: 2026-12-13\n")
    assert page in commit_check(repo, "fix: run twice").stderr
    stage(repo, page, original.replace("once", "twice"))
    assert commit_check(repo, "fix: run twice").returncode == 0


def test_local_coverage_and_exclusions(repo):
    stage(repo, "docs/system/operations.md", "Covers: mac/ ops/\nOperations.\n")
    stage(repo, "docs/system/README.md", "Local-Covers: mac/gjc-extensions/\nExtensions.\n")
    stage(repo, "mac/tool.py", "x = 1\n")
    commit(repo, "docs: register coverage")
    stage(repo, "mac/tool.py", "x = 1  \n")
    stage(repo, "mac/a.test.ts", "test('works', () => {});\n")
    stage(repo, "ops/documented.sha256", "manifest\n")
    assert commit_check(repo, "test: validate behavior").returncode == 0
    stage(repo, "mac/gjc-extensions/demo.ts", "export const x = 1;\n")
    result = commit_check(repo, "feat: demo")
    assert result.returncode == 1 and "README.md" in result.stderr
    assert "operations.md" not in result.stderr


@pytest.mark.parametrize("message", [
    "update files", "fix: " + "x" * 68, "fix: a" + chr(0x2014) + "b",
    "fix: x" + chr(0x1F680), "fix: x\n\nCo-authored-by: Claude <bot@example.org>",
])
def test_invalid_message(repo, message):
    assert commit_check(repo, message).returncode == 1


def test_subject_limit_and_human_credit(repo):
    assert commit_check(repo, "fix: " + "x" * 67 + "\n\nCo-authored-by: Jo <jo@example.org>").returncode == 0


@pytest.mark.parametrize("path", ["evidence/run/log.txt", "docs/handoff.md", ".env", "a/.bot_token"])
def test_private_paths_block_even_with_approval(repo, path):
    stage(repo, path, "data\n")
    r = commit_check(repo, "chore: x\n\nApproved-by: owner\n")
    assert r.returncode == 1 and "leak" in r.stderr


def test_secret_string_blocks(repo):
    stage(repo, "src/c.py", 'TOKEN = "ghp_' + "a" * 36 + '"\n')
    r = commit_check(repo, "feat: c\n")
    assert r.returncode == 1 and "secret" in r.stderr


def test_adding_skip_passes_without_approval(repo):
    stage(repo, "tests/a.test.js", "it.skip('a', () => {})\n")
    assert commit_check(repo, "test: skip a\n").returncode == 0


def test_pytest_skip_passes_without_approval(repo):
    stage(repo, "tests/test_b.py", "import pytest\n@pytest.mark.skip\ndef test_b():\n    pass\n")
    assert commit_check(repo, "test: skip b\n").returncode == 0


def test_deleting_test_passes_without_approval(repo):
    stage(repo, "tests/test_b.py", None)
    assert commit_check(repo, "test: drop b\n").returncode == 0


@pytest.mark.parametrize("path", [
    "ops/deploy.sh", "ops/hooks/policy.py", "oci/AGENTS.md", ".github/workflows/policy.yml",
])
def test_gate_files_pass_without_approval(repo, path):
    stage(repo, path, "x\n")
    assert commit_check(repo, "chore: gate\n").returncode == 0


def test_editing_test_body_passes(repo):
    stage(repo, "tests/a.test.js", "it('a', () => { expect(1).toBe(1) })\n")
    assert commit_check(repo, "test: a\n").returncode == 0


def test_range_passes_for_valid_commits(repo):
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "src/x.py", "x = 1\n")
    head = commit(repo, "feat: add x")
    assert range_check(repo, base, head).returncode == 0


def test_range_checks_each_commit_not_only_final_tree(repo):
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "src/token.py", 'TOKEN = "ghp_' + "a" * 36 + '"\n')
    commit(repo, "feat: add token")
    stage(repo, "src/token.py", "TOKEN = None\n")
    head = commit(repo, "fix: remove token")
    result = range_check(repo, base, head)
    assert result.returncode == 1 and "secret" in result.stderr


def test_range_checks_commit_message_but_not_test_weakening(repo):
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "tests/a.test.js", "it.skip('a', () => {})\n")
    head = commit(repo, "weaken tests")
    result = range_check(repo, base, head)
    assert result.returncode == 1
    assert "conventional commit subject" in result.stderr
    assert "Approved-by: owner" not in result.stderr


def test_range_accepts_policy_changes_without_approval(repo):
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "ops/hooks/policy.py", "# policy\n")
    head = commit(repo, "chore: update policy")
    assert range_check(repo, base, head).returncode == 0


def test_range_accepts_policy_workflow_without_approval(repo):
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, ".github/workflows/policy.yml", "name: policy\n")
    head = commit(repo, "ci: update policy workflow")
    assert range_check(repo, base, head).returncode == 0


def test_range_accepts_skipped_test_without_approval(repo):
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "tests/a.test.js", "it.skip('a', () => {})\n")
    head = commit(repo, "test: skip a")
    assert range_check(repo, base, head).returncode == 0


def test_range_accepts_deleted_test_without_approval(repo):
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "tests/test_b.py", None)
    head = commit(repo, "test: remove b")
    assert range_check(repo, base, head).returncode == 0


@pytest.mark.parametrize("base,head", [("not-a-sha", "0" * 40), ("0" * 40, "f" * 40)])
def test_range_rejects_invalid_commit_ids(repo, base, head):
    result = range_check(repo, base, head)
    assert result.returncode == 1 and "invalid commit range" in result.stderr
