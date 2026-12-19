"""capture-sync.sh is the writer preflight: any receipt sync or vault pull failure must exit non-zero."""
from pathlib import Path
import os
import shutil
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "oci-gajaeway/knowledge/vault-pipeline/capture-sync.sh"


def run(tmp_path, sync_rc, pull_rc):
    if shutil.which("bash") is None:
        pytest.skip("bash unavailable")
    pending = tmp_path / "pending"
    pending.mkdir()
    (pending / "r1.json").write_text('{"write_state":"applied"}')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("sync.sh", f"exit {sync_rc}"), ("knowledge", f'[ "$1" = pull ] && exit {pull_rc}\nexit 0'),
                       ("node", "cat >/dev/null\nexit 0"), ("date", 'echo 2026-11-06T00:00:00+00:00'),
                       ("flock", "exit 0")):
        path = bin_dir / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)
    replace = {"PENDING_DIR": pending, "SYNCED_DIR": tmp_path / "synced", "BLOCKED_DIR": tmp_path / "blocked",
               "SYNC": bin_dir / "sync.sh", "LOG": tmp_path / "log", "KNOWLEDGE": bin_dir / "knowledge"}
    lines = []
    for line in SCRIPT.read_text().splitlines():
        key = line.split("=", 1)[0]
        lines.append(f"{key}={replace[key]}" if key in replace and "=" in line else line)
    script = tmp_path / "capture-sync.sh"
    script.write_text(("\n".join(lines) + "\n").replace("/workspace/opt/knowledge/", str(tmp_path) + "/"))
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
    result = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    return result.returncode, sorted(p.name for p in pending.iterdir())


def test_success_moves_receipt_and_exits_zero(tmp_path):
    assert run(tmp_path, 0, 0) == (0, [])


def test_receipt_sync_failure_exits_nonzero_and_keeps_receipt(tmp_path):
    assert run(tmp_path, 1, 0) == (1, ["r1.json"])


def test_pull_failure_exits_nonzero_even_after_successful_sync(tmp_path):
    assert run(tmp_path, 0, 1) == (1, [])
