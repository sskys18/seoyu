"""Local Git fixtures for receipt-bounded vault synchronization."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRATCH = (
    ROOT
    / ".gjc/evidence/knowledge/01a14d38-3828-738a-b68f-68b33aebb93f/sync-tests"
)
SYNC_SCRIPT = ROOT / "oci-gajaeway/knowledge/vault-pipeline/sync.sh"
_FIXTURE_SPEC = importlib.util.spec_from_file_location(
    "_sync_index_fixtures", ROOT / "tests/test_index_knowledge.py"
)
assert _FIXTURE_SPEC is not None and _FIXTURE_SPEC.loader is not None
fixtures = importlib.util.module_from_spec(_FIXTURE_SPEC)
sys.modules[_FIXTURE_SPEC.name] = fixtures
_FIXTURE_SPEC.loader.exec_module(fixtures)
_LAUNCHER_SPEC = importlib.util.spec_from_file_location(
    "_sync_knowledge_launcher", ROOT / "oci-gajaeway/knowledge/knowledge.py"
)
assert _LAUNCHER_SPEC is not None and _LAUNCHER_SPEC.loader is not None
launcher = importlib.util.module_from_spec(_LAUNCHER_SPEC)
sys.modules[_LAUNCHER_SPEC.name] = launcher
_LAUNCHER_SPEC.loader.exec_module(launcher)

SOURCE_COPIES = {
    "knowledge.py": ROOT / "oci-gajaeway/knowledge/knowledge.py",
    "vault-pipeline/compile.py": ROOT / "oci-gajaeway/knowledge/vault-pipeline/compile.py",
    "research-index/index.py": ROOT / "oci-gajaeway/knowledge/research-index/index.py",
    "research-index/search.py": ROOT / "oci-gajaeway/knowledge/research-index/search.py",
}


def run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True, capture_output=True
    )
    return result.stdout.strip()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SyncKnowledgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = fixtures.IndexWorkspace()
        self.addCleanup(self.workspace.close)
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="sync-", dir=SCRATCH)
        self.base = Path(self.temporary.name)
        self.remote = self.base / "vault.git"
        self.vault = self.base / "vault"
        run_git(self.base, "init", "--quiet", "--bare", str(self.remote))
        run_git(self.base, "clone", "--quiet", str(self.remote), str(self.vault))
        run_git(self.vault, "checkout", "--quiet", "-b", "main")
        run_git(self.vault, "config", "user.name", "Sync Fixture")
        run_git(self.vault, "config", "user.email", "sync-fixture@example.invalid")
        (self.vault / "approved.txt").write_bytes(b"before\n")
        (self.vault / "owner.txt").write_bytes(b"owner baseline\n")
        run_git(self.vault, "add", "--", "approved.txt", "owner.txt")
        run_git(self.vault, "commit", "--quiet", "-m", "fixture baseline")
        run_git(self.vault, "push", "--quiet", "--set-upstream", "origin", "main")
        self.run_remote_git("symbolic-ref", "HEAD", "refs/heads/main")
        install_path = self.workspace.runtime / "install.json"
        install = json.loads(install_path.read_text(encoding="utf-8"))
        install["vault"] = str(self.vault.resolve())
        for relative, source in SOURCE_COPIES.items():
            target = self.workspace.source_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            data = source.read_bytes()
            target.write_bytes(data)
            install["files"][relative] = digest(data)
        install_path.write_text(
            json.dumps(install, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        release_path = self.workspace.runtime / "state/release.json"
        release = json.loads(release_path.read_text(encoding="utf-8"))
        release["manifest_sha256"] = fixtures.canonical_digest(install)
        release_path.write_text(
            json.dumps(release, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def run_remote_git(self, *args: str) -> str:
        return run_git(self.base, "--git-dir", str(self.remote), *args)

    def make_receipt(self, after: bytes, *, path: str = "approved.txt") -> Path:
        receipt_dir = self.workspace.project_root / ".gjc/knowledge/receipts/pending"
        receipt_dir.mkdir(parents=True, exist_ok=True)
        receipt = receipt_dir / "sync-fixture-run.json"
        before = (self.vault / path).read_bytes()
        install = json.loads(
            (self.workspace.runtime / "install.json").read_text(encoding="utf-8")
        )
        payload = {
            "schema": "knowledge/1",
            "release": install["release"],
            "run_id": "sync-fixture-run",
            "manifest_sha256": "a" * 64,
            "write_state": "applied",
            "files": [
                {
                    "path": path,
                    "before_sha256": digest(before),
                    "after_sha256": digest(after),
                }
            ],
            "conflicts": [],
            "sync": {"state": "not-attempted", "reference": None},
            "delivery": {"state": "not-attempted", "reference": None},
        }
        receipt.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        return receipt

    def sync(self, receipt: Path) -> subprocess.CompletedProcess:
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = [
            "sync",
            "--receipt",
            str(receipt),
            "--message",
            "fixture: receipt sync",
        ]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = launcher.main(argv, runtime=str(self.workspace.runtime))
        return subprocess.CompletedProcess(
            argv, code, stdout.getvalue(), stderr.getvalue()
        )

    def advance_remote(
        self, path: str = "remote.txt", content: bytes = b"remote\n"
    ) -> str:
        other = self.base / "upstream-clone"
        run_git(self.base, "clone", "--quiet", str(self.remote), str(other))
        run_git(other, "config", "user.name", "Remote Fixture")
        run_git(other, "config", "user.email", "remote-fixture@example.invalid")
        (other / path).write_bytes(content)
        run_git(other, "add", "--", path)
        run_git(other, "commit", "--quiet", "-m", "remote update")
        run_git(other, "push", "--quiet", "origin", "main")
        return run_git(other, "rev-parse", "HEAD")

    def sync_receipt(self, receipt: Path, state: str) -> dict:
        path = self.sync_receipt_path(receipt, state)
        return json.loads(path.read_text(encoding="utf-8"))

    def sync_receipt_path(self, receipt: Path, state: str) -> Path:
        matches = list(receipt.parent.glob(f"{receipt.name}.sync-{state}-*.json"))
        self.assertTrue(matches, f"missing {state} sync receipt")
        return max(matches, key=lambda path: (path.stat().st_mtime_ns, path.name))

    def test_commits_only_receipt_files_and_records_success(self) -> None:
        receipt = self.make_receipt(b"after\n")
        source_bytes = receipt.read_bytes()
        (self.vault / "approved.txt").write_bytes(b"after\n")

        result = self.sync(receipt)

        self.assertEqual(result.returncode, 0, result.stderr)
        changed = run_git(
            self.vault,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--no-renames",
            "HEAD",
        ).splitlines()
        self.assertEqual(changed, ["approved.txt"])
        self.assertEqual(
            run_git(self.vault, "rev-parse", "HEAD"),
            self.run_remote_git("rev-parse", "refs/heads/main"),
        )
        self.assertEqual(receipt.read_bytes(), source_bytes)
        synced = self.sync_receipt(receipt, "succeeded")
        self.assertEqual(synced["sync"]["state"], "succeeded")
        self.assertEqual(synced["sync"]["reference"], run_git(self.vault, "rev-parse", "HEAD"))
        self.assertTrue(list(receipt.parent.glob(f"{receipt.name}.sync-pending-*.json")))
        succeeded_path = self.sync_receipt_path(receipt, "succeeded")
        self.assertEqual(result.stdout, f"{succeeded_path}\n")

        retry = self.sync(receipt)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(retry.stdout, f"{succeeded_path}\n")

    def rewrite_release(self, path: Path, release: str) -> None:
        # keep the mtime: the latest sync receipt is chosen by modification time
        times = path.stat()
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["release"] = release
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))

    def test_succeeded_receipt_from_an_earlier_release_stays_succeeded(self) -> None:
        receipt = self.make_receipt(b"after\n")
        (self.vault / "approved.txt").write_bytes(b"after\n")
        self.assertEqual(self.sync(receipt).returncode, 0)
        succeeded_path = self.sync_receipt_path(receipt, "succeeded")
        for path in receipt.parent.glob(f"{receipt.name}*"):
            self.rewrite_release(path, "knowledge-0000000000000000")
        head = run_git(self.vault, "rev-parse", "HEAD")

        retry = self.sync(receipt)

        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(retry.stdout, f"{succeeded_path}\n")
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD"), head)

    def test_succeeded_sync_wins_over_a_newer_pending_sibling(self) -> None:
        receipt = self.make_receipt(b"after\n")
        (self.vault / "approved.txt").write_bytes(b"after\n")
        self.assertEqual(self.sync(receipt).returncode, 0)
        succeeded_path = self.sync_receipt_path(receipt, "succeeded")
        # a restore can leave a stale pending sibling looking newest; the note then changes again
        pending = json.loads(succeeded_path.read_text(encoding="utf-8"))
        pending["sync"]["state"] = "pending"
        stale = receipt.with_name(f"{receipt.name}.sync-pending-9999999999999999999-stale.json")
        stale.write_text(json.dumps(pending, sort_keys=True), encoding="utf-8")
        later = succeeded_path.stat().st_mtime_ns + 10_000_000_000
        os.utime(stale, ns=(later, later))
        (self.vault / "approved.txt").write_bytes(b"changed later\n")
        head = run_git(self.vault, "rev-parse", "HEAD")

        retry = self.sync(receipt)

        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(retry.stdout, f"{succeeded_path}\n")
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD"), head)
        self.assertFalse(list(receipt.parent.glob(f"{receipt.name}.sync-failed-*.json")))

    def test_unsynced_receipt_from_another_release_names_the_reason(self) -> None:
        receipt = self.make_receipt(b"after\n")
        (self.vault / "approved.txt").write_bytes(b"after\n")
        self.rewrite_release(receipt, "knowledge-0000000000000000")
        baseline = run_git(self.vault, "rev-parse", "HEAD")

        result = self.sync(receipt)

        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "knowledge: error: sync_failed: unsynced receipt belongs to another release",
            result.stderr,
        )
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD"), baseline)
        self.assertFalse(list(receipt.parent.glob(f"{receipt.name}.sync-*.json")))

    def test_failed_push_finishes_after_a_release_change(self) -> None:
        receipt = self.make_receipt(b"after\n")
        (self.vault / "approved.txt").write_bytes(b"after\n")
        hook = self.remote / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        failed = self.sync(receipt)
        self.assertEqual(failed.returncode, 2)
        self.assertIn("git push failed", failed.stderr)
        committed = run_git(self.vault, "rev-parse", "HEAD")
        self.assertNotEqual(committed, self.run_remote_git("rev-parse", "refs/heads/main"))
        # a deploy between the commit and the push changes the live release
        for path in receipt.parent.glob(f"{receipt.name}*"):
            self.rewrite_release(path, "knowledge-0000000000000000")
        hook.unlink()

        retry = self.sync(receipt)

        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD"), committed)
        self.assertEqual(self.run_remote_git("rev-parse", "refs/heads/main"), committed)
        self.assertEqual(self.sync_receipt(receipt, "succeeded")["sync"]["reference"], committed)

    def test_missing_receipt_fails_clearly(self) -> None:
        baseline = run_git(self.vault, "rev-parse", "HEAD")

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = launcher.main(["sync"], runtime=str(self.workspace.runtime))

        self.assertNotEqual(code, 0)
        self.assertIn("invalid_arguments", stderr.getvalue())
        self.assertEqual(
            SYNC_SCRIPT.read_text(encoding="utf-8"),
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            "if [ -e /workspace/opt/knowledge/release-hold.json ] || [ -L /workspace/opt/knowledge/release-hold.json ]; then\n"
            "  printf '%s\\n' 'knowledge sync refused: release held' >&2\n"
            "  printf '%s\\n' \"$(date -Is) knowledge sync refused: release held\" >> /workspace/tg/data/vault-sync.log\n"
            "  exit 1\n"
            "fi\n"
            'exec /workspace/opt/knowledge/bin/knowledge sync "$@"\n',
        )
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD"), baseline)

    def test_refuses_an_extra_staged_path_without_committing(self) -> None:
        receipt = self.make_receipt(b"after\n")
        (self.vault / "approved.txt").write_bytes(b"after\n")
        (self.vault / "extra.txt").write_bytes(b"staged owner work\n")
        run_git(self.vault, "add", "--", "extra.txt")
        baseline = run_git(self.vault, "rev-parse", "HEAD")

        result = self.sync(receipt)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sync_failed", result.stderr)
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD"), baseline)
        self.assertEqual(
            run_git(self.vault, "diff", "--cached", "--name-only", "--no-renames"),
            "extra.txt",
        )
        self.assertEqual(
            self.sync_receipt(receipt, "failed")["sync"]["state"], "failed"
        )

    def test_refuses_a_receipt_hash_mismatch(self) -> None:
        receipt = self.make_receipt(b"expected\n")
        (self.vault / "approved.txt").write_bytes(b"different\n")
        baseline = run_git(self.vault, "rev-parse", "HEAD")

        result = self.sync(receipt)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sync_failed", result.stderr)
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD"), baseline)
        self.assertEqual(run_git(self.vault, "diff", "--cached", "--name-only"), "")
        self.assertEqual(self.sync_receipt(receipt, "failed")["sync"]["reference"], None)

    def test_unrelated_dirty_file_is_untouched_and_not_committed(self) -> None:
        receipt = self.make_receipt(b"after\n")
        (self.vault / "approved.txt").write_bytes(b"after\n")
        (self.vault / "owner.txt").write_bytes(b"owner edit must remain\n")

        result = self.sync(receipt)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.vault / "owner.txt").read_bytes(), b"owner edit must remain\n"
        )
        changed = run_git(
            self.vault,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--no-renames",
            "HEAD",
        ).splitlines()
        self.assertEqual(changed, ["approved.txt"])
        self.assertIn("owner.txt", run_git(self.vault, "status", "--short"))
        self.assertEqual(
            self.run_remote_git("rev-parse", "refs/heads/main"),
            run_git(self.vault, "rev-parse", "HEAD"),
        )

    def test_non_fast_forward_rebases_only_a_clean_worktree(self) -> None:
        remote_sha = self.advance_remote()
        receipt = self.make_receipt(b"after\n")
        (self.vault / "approved.txt").write_bytes(b"after\n")

        result = self.sync(receipt)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD^"), remote_sha)
        self.assertEqual((self.vault / "remote.txt").read_bytes(), b"remote\n")
        self.assertEqual(
            self.run_remote_git("rev-parse", "refs/heads/main"),
            run_git(self.vault, "rev-parse", "HEAD"),
        )
        self.assertEqual(
            self.sync_receipt(receipt, "succeeded")["sync"]["state"], "succeeded"
        )

    def test_non_fast_forward_with_dirty_worktree_blocks_without_fetch(self) -> None:
        remote_sha = self.advance_remote()
        tracked_upstream = run_git(self.vault, "rev-parse", "refs/remotes/origin/main")
        receipt = self.make_receipt(b"after\n")
        (self.vault / "approved.txt").write_bytes(b"after\n")
        (self.vault / "owner.txt").write_bytes(b"preserve this local edit\n")

        result = self.sync(receipt)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sync_failed", result.stderr)
        self.assertEqual(
            run_git(self.vault, "rev-parse", "refs/remotes/origin/main"), tracked_upstream
        )
        self.assertEqual(self.run_remote_git("rev-parse", "refs/heads/main"), remote_sha)
        self.assertEqual(
            (self.vault / "owner.txt").read_bytes(), b"preserve this local edit\n"
        )
        failed = self.sync_receipt(receipt, "failed")
        self.assertEqual(failed["sync"]["state"], "failed")
        commit_a = run_git(self.vault, "rev-parse", "HEAD")
        self.assertEqual(failed["sync"]["reference"], commit_a)

        (self.vault / "owner.txt").write_bytes(b"owner baseline\n")
        retry = self.sync(receipt)

        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(
            self.run_remote_git("rev-parse", "refs/heads/main"),
            run_git(self.vault, "rev-parse", "HEAD"),
        )
        self.assertEqual(
            self.sync_receipt(receipt, "succeeded")["sync"]["state"], "succeeded"
        )


    def test_lint_gates_the_committed_notes_only(self) -> None:
        invalid = (
            "---\ntype: project\ntitle: Invalid\naliases: nope\ntags: []\n"
            "date: 2026-10-20\n---\n# Invalid\n"
        )
        (self.vault / "note.md").write_text(invalid, encoding="utf-8")
        (self.vault / "awaiting-review.md").write_text(invalid, encoding="utf-8")
        run_git(self.vault, "add", "--", "note.md", "awaiting-review.md")
        run_git(self.vault, "commit", "--quiet", "-m", "fixture notes")
        run_git(self.vault, "push", "--quiet")

        broken = self.make_receipt(invalid.replace("# Invalid", "# Still invalid").encode(), path="note.md")
        (self.vault / "note.md").write_text(invalid.replace("# Invalid", "# Still invalid"), encoding="utf-8")
        refused = self.sync(broken)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("ERROR note.md: aliases:invalid-string-list", refused.stderr)
        self.assertEqual(self.sync_receipt(broken, "failed")["sync"]["state"], "failed")

        valid = invalid.replace("aliases: nope", "aliases: []")
        (self.vault / "note.md").write_text(invalid, encoding="utf-8")
        broken.unlink()
        for sidecar in broken.parent.glob(broken.name + ".sync-*.json"):
            sidecar.unlink()
        fixed = self.make_receipt(valid.encode(), path="note.md")
        (self.vault / "note.md").write_text(valid, encoding="utf-8")
        result = self.sync(fixed)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("awaiting-review.md", result.stderr, "unrelated notes are not linted")
        self.assertEqual(self.run_remote_git("rev-parse", "refs/heads/main"), run_git(self.vault, "rev-parse", "HEAD"))
        self.assertEqual(self.sync_receipt(fixed, "succeeded")["sync"]["state"], "succeeded")


    def pull(self) -> subprocess.CompletedProcess:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = launcher.main(["pull"], runtime=str(self.workspace.runtime))
        return subprocess.CompletedProcess(["pull"], code, stdout.getvalue(), stderr.getvalue())

    def test_pull_fast_forwards_only_a_clean_vault_under_an_active_release(self) -> None:
        remote_sha = self.advance_remote()
        (self.vault / "owner.txt").write_bytes(b"local edit\n")
        dirty = self.pull()
        self.assertEqual(dirty.returncode, 2)
        self.assertIn("pull_failed", dirty.stderr)
        self.assertNotEqual(run_git(self.vault, "rev-parse", "HEAD"), remote_sha)
        self.assertEqual((self.vault / "owner.txt").read_bytes(), b"local edit\n")
        run_git(self.vault, "checkout", "--", "owner.txt")

        state_path = self.workspace.runtime / "state/release.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        blocked = dict(state, phase="blocked")
        state_path.write_text(json.dumps(blocked, sort_keys=True), encoding="utf-8")
        refused = self.pull()
        self.assertNotEqual(refused.returncode, 0)
        self.assertNotEqual(run_git(self.vault, "rev-parse", "HEAD"), remote_sha)
        state_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")

        pulled = self.pull()
        self.assertEqual(pulled.returncode, 0, pulled.stderr)
        self.assertEqual(run_git(self.vault, "rev-parse", "HEAD"), remote_sha)
        self.assertEqual(pulled.stdout.strip(), remote_sha)


if __name__ == "__main__":
    unittest.main()
