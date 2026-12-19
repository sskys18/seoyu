"""Exercise the plain-text kernel report without network or SSH."""
import os
import json
from pathlib import Path
import subprocess


SCRIPT = Path(__file__).resolve().parents[1] / "mac/skills/daily/kernel_watch.sh"


def run_watch(tmp_path, ssh_body, curl_body):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"kernel_watch_hosts": [
        "oci.example|ubuntu@oci.example|linux|noble|linux",
        "example-host|ubuntu@example-host|linux-oracle-6.8|jammy|linux-oracle-6.8",
    ]}))
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/bash\n" + curl_body + "\n")
    curl.chmod(0o755)
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/bash\n" + ssh_body + "\n")
    ssh.chmod(0o755)
    source = SCRIPT.read_text().replace("/usr/bin/curl", str(curl))
    script = tmp_path / "watch.sh"
    script.write_text(source)
    return subprocess.run(["bash", str(script)], text=True, capture_output=True,
                          env={**os.environ, "SEOYU_PROFILE": str(profile), "PATH": f"{tmp_path}:{os.environ['PATH']}"})


def test_plain_report_covers_patched_and_failed_host(tmp_path):
    api = """echo '{"packages":[{"name":"linux","statuses":[{"release_codename":"noble","status":"released","description":"6.8.0-149.149"}]},{"name":"linux-oracle-6.8","statuses":[{"release_codename":"jammy","status":"released","description":"6.8.0-149.149"}]}]}'"""
    ssh = """case "$*" in *example-host*) exit 1;; esac
printf '6.8.0-149-generic\\n6.8.0-149.149\\nactive\\n'"""
    result = run_watch(tmp_path, ssh, api)
    assert result.returncode == 0
    assert result.stdout.startswith("[커널] CVE-2026-98432 점검\n\n서버 상태\n  · ")
    assert "패치됨" in result.stdout
    assert "osaka" not in result.stdout.lower()
    assert "oci.example" in result.stdout
    assert "  · example-host: SSH 실패" in result.stdout
    assert "kernel_watch 제거 가능" not in result.stdout
    assert "<b>" not in result.stdout


def test_api_failure_preserves_first_line(tmp_path):
    result = run_watch(tmp_path, "exit 1", "exit 1")
    assert result.returncode == 1
    assert result.stdout.strip() == "[커널] CVE-2026-98432: Ubuntu CVE API 조회 실패"


def test_all_patched_reports_retirement(tmp_path):
    api = """echo '{"packages":[{"name":"linux","statuses":[{"release_codename":"noble","status":"released","description":"6.8.0-149.149"}]},{"name":"linux-oracle-6.8","statuses":[{"release_codename":"jammy","status":"released","description":"6.8.0-149.149"}]}]}'"""
    ssh = "printf '6.8.0-149-generic\\n6.8.0-149.149\\ninactive\\n'"
    result = run_watch(tmp_path, ssh, api)
    assert result.returncode == 0
    assert "\n\n처리\n  · 모든 Ubuntu 서버 패치 완료: kernel_watch 제거 가능" in result.stdout
