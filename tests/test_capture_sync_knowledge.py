"""Exercise capture receipt batching without a live sync, log, or Telegram sender."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "oci-gajaeway/knowledge/vault-pipeline/capture-sync.sh"
SCRATCH = ROOT / "evidence/test-evidence/trending/01a14d38-3828-738a-b68f-68b33aebb93f/scratch-capture"


class CaptureSyncTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(prefix="capture-sync-", dir=SCRATCH)
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.pending = self.base / "receipts/pending"
        self.synced = self.base / "receipts/synced"
        self.pending.mkdir(parents=True)
        self.log = self.base / "vault-sync.log"
        self.sync_calls = self.base / "sync-calls.log"
        self.sender_calls = self.base / "sender-calls.jsonl"
        self.sync = self.base / "sync.sh"
        self.sender = self.base / "sender.js"
        self.script = self.base / "capture-sync.sh"
        self.remote = self.base / "vault.git"
        self.vault = self.base / "vault"
        self.upstream = self.base / "upstream"
        git = lambda *args, cwd=self.base: subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
        self.git = git
        git("init", "-q", "--bare", "-b", "main", str(self.remote))
        git("clone", "-q", str(self.remote), str(self.upstream))
        for repo in (self.upstream,):
            git("config", "user.name", "Fixture", cwd=repo); git("config", "user.email", "fixture@example.invalid", cwd=repo)
        (self.upstream / "note.md").write_text("one\n", encoding="utf-8")
        git("add", "note.md", cwd=self.upstream); git("commit", "-qm", "one", cwd=self.upstream); git("push", "-q", "origin", "HEAD:main", cwd=self.upstream)
        git("clone", "-q", str(self.remote), str(self.vault))

        sync_body = """#!/usr/bin/env bash
set -uo pipefail
receipt=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --receipt) receipt=$2; shift 2 ;;
    --message) shift 2 ;;
    *) shift ;;
  esac
done
name=${receipt##*/}
printf '%s\\n' "$name" >> "$SYNC_CALLS"
if [ "$name" = "02-failure.json" ]; then
  printf 'failure receipt\\n' > "${receipt}.sync-failed-fixture.json"
  printf 'sync failed fixture\\n'
  exit 17
fi
printf 'success receipt\\n' > "${receipt}.sync-succeeded-fixture.json"
printf 'sync succeeded\\n'
"""
        self.sync.write_text(sync_body, encoding="utf-8")
        self.sync.chmod(0o755)
        self.sender.write_text(
            "const fs = require('fs');\n"
            "let body = '';\n"
            "process.stdin.setEncoding('utf8');\n"
            "process.stdin.on('data', chunk => { body += chunk; });\n"
            "process.stdin.on('end', () => fs.appendFileSync(process.env.SENDER_CALLS, "
            "JSON.stringify({args: process.argv.slice(2), body}) + '\\n'));\n",
            encoding="utf-8",
        )

        source = SCRIPT.read_text(encoding="utf-8")
        bindings = {
            "PENDING_DIR=/workspace/.gjc/knowledge/receipts/pending":
                "PENDING_DIR=" + shlex.quote(str(self.pending)),
            "SYNCED_DIR=/workspace/.gjc/knowledge/receipts/synced":
                "SYNCED_DIR=" + shlex.quote(str(self.synced)),
            "BLOCKED_DIR=/workspace/.gjc/knowledge/receipts/blocked":
                "BLOCKED_DIR=" + shlex.quote(str(self.base / "receipts/blocked")),
            "SYNC=/home/ubuntu/.gajaeway/workspace/knowledge/vault-pipeline/sync.sh":
                "SYNC=" + shlex.quote(str(self.sync)),
            "LOG=/workspace/tg/data/vault-sync.log":
                "LOG=" + shlex.quote(str(self.log)),
            "SENDER=/workspace/tg/alert/send.js":
                "SENDER=" + shlex.quote(str(self.sender)),
            "KNOWLEDGE=/workspace/opt/knowledge/bin/knowledge":
                "KNOWLEDGE=" + shlex.quote(str(self.base / "knowledge")),
        }
        for original, replacement in bindings.items():
            self.assertEqual(source.count(original), 1, original)
            source = source.replace(original, replacement, 1)
        source = source.replace("/workspace/opt/knowledge/", str(self.base) + "/")
        self.script.write_text(source, encoding="utf-8")
        self.script.chmod(0o755)
        # launcher stand-in for `knowledge pull` (its lease/release behavior is tested in test_knowledge_cli)
        (self.base / "knowledge").write_text(
            '#!/bin/bash\n[ "$1" = pull ] || exit 64\necho pull >> "$PULL_CALLS"\n'
            f'[ -z "$(git -C {shlex.quote(str(self.vault))} status --porcelain)" ] || {{ echo "knowledge: error: pull_failed" >&2; exit 2; }}\n'
            f'git -C {shlex.quote(str(self.vault))} pull --ff-only -q || {{ echo "knowledge: error: pull_failed" >&2; exit 2; }}\n',
            encoding="utf-8")
        (self.base / "knowledge").chmod(0o755)
        self.pull_calls = self.base / "pull-calls.log"
        flock = self.base / "flock"
        flock.write_text('#!/bin/bash\n[ "$*" = "-x 9" ] || exit 64\nexit "${FLOCK_RC:-0}"\n', encoding="utf-8")
        flock.chmod(0o755)
        self.environment = dict(os.environ, PATH=f"{self.base}:{os.environ['PATH']}", SYNC_CALLS=str(self.sync_calls),
                               SENDER_CALLS=str(self.sender_calls), PULL_CALLS=str(self.pull_calls))

    def test_release_hold_blocks_receipts_and_pull(self):
        (self.base / "release-hold.json").write_text("{}", encoding="utf-8")
        (self.pending / "01-success.json").write_text('{"write_state":"applied"}', encoding="utf-8")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("release held", result.stderr)
        self.assertTrue((self.pending / "01-success.json").exists())
        self.assertFalse(self.sync_calls.exists())
        self.assertFalse(self.pull_calls.exists())

    def test_lock_failure_blocks_receipts_and_pull(self):
        (self.pending / "01-success.json").write_text('{"write_state":"applied"}', encoding="utf-8")
        result = subprocess.run([str(self.script)], env={**self.environment, "FLOCK_RC": "1"}, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.pending / "01-success.json").exists())
        self.assertFalse(self.sync_calls.exists())
        self.assertFalse(self.pull_calls.exists())

    def test_blocked_receipt_is_parked_without_sync_or_notice(self):
        (self.pending / "compile-blocked.json").write_text('{"run_id":"fixture","write_state":"blocked"}\n', encoding="utf-8")
        (self.pending / "01-success.json").write_text('{"run_id":"fixture","write_state":"applied"}\n', encoding="utf-8")
        result = subprocess.run([str(self.script)], env=self.environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.sync_calls.read_text(encoding="utf-8").split(), ["01-success.json"])
        self.assertEqual(sorted(p.name for p in (self.base / "receipts/blocked").iterdir()), ["compile-blocked.json"])
        self.assertFalse(self.sender_calls.exists())
        self.assertIn("parked blocked receipt compile-blocked.json", self.log.read_text(encoding="utf-8"))

    def test_order_move_retry_and_failure_only_notice(self):
        for name in ("03-success.json", "02-failure.json", "01-success.json"):
            (self.pending / name).write_text('{"run_id":"fixture"}\n', encoding="utf-8")

        result = subprocess.run(["/bin/bash", str(self.script)], cwd=ROOT,
                                env=self.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1, "any failed receipt fails the run: " + result.stdout + result.stderr)
        self.assertEqual(self.sync_calls.read_text(encoding="utf-8").splitlines(), [
            "01-success.json", "02-failure.json", "03-success.json",
        ])

        self.assertEqual(sorted(path.name for path in self.synced.iterdir()), [
            "01-success.json", "01-success.json.sync-succeeded-fixture.json",
            "03-success.json", "03-success.json.sync-succeeded-fixture.json",
        ])
        self.assertEqual(sorted(path.name for path in self.pending.iterdir()), [
            "02-failure.json", "02-failure.json.sync-failed-fixture.json",
        ])

        log_lines = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(log_lines), 3)
        self.assertIn("rc=0 sync succeeded", log_lines[0])
        self.assertIn("rc=17 sync failed fixture", log_lines[1])
        self.assertIn("rc=0 sync succeeded", log_lines[2])

        notices = [json.loads(line) for line in self.sender_calls.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["args"], ["msg"])
        self.assertIn("<b>[Vault]</b>", notices[0]["body"])
        self.assertIn("capture sync 실패 (rc=17)", notices[0]["body"])
        self.assertIn("\n\n<b>상세</b>\n<blockquote expandable>sync failed fixture</blockquote>", notices[0]["body"])
        self.assertIn("sync failed fixture", notices[0]["body"])


    def advance_origin(self, text):
        (self.upstream / "note.md").write_text(text, encoding="utf-8")
        self.git("commit", "-qam", text.strip(), cwd=self.upstream)
        self.git("push", "-q", "origin", "HEAD:main", cwd=self.upstream)
        return self.git("rev-parse", "HEAD", cwd=self.upstream)

    def run_script(self):
        return subprocess.run(["/bin/bash", str(self.script)], cwd=ROOT,
                              env=self.environment, capture_output=True, text=True, timeout=60)

    def test_idle_run_fast_forwards_the_vault_quietly(self):
        head = self.advance_origin("two\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.vault), head)
        self.assertFalse(self.sender_calls.exists(), "a clean fast-forward sends nothing")
        self.assertFalse(self.log.exists())
        self.assertEqual(self.pull_calls.read_text(encoding="utf-8").split(), ["pull"])

    def test_dirty_vault_is_reported_and_left_alone(self):
        self.advance_origin("two\n")
        (self.vault / "note.md").write_text("local edit\n", encoding="utf-8")
        result = self.run_script()
        self.assertEqual(result.returncode, 1, "a failed fast-forward fails the run: " + result.stdout + result.stderr)
        self.assertEqual((self.vault / "note.md").read_text(encoding="utf-8"), "local edit\n")
        self.assertIn("vault fast-forward failed", self.log.read_text(encoding="utf-8"))
        notices = [json.loads(line) for line in self.sender_calls.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(notices), 1)
        self.assertIn("vault fast-forward failed", notices[0]["body"])


if __name__ == "__main__":
    unittest.main()
