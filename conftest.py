from __future__ import annotations

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent


@pytest.fixture(autouse=True)
def imported_profile(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide fake private settings (config/settings.schema.json) to every test.

    The profile lives outside the test's own tmp_path so tests that inspect tmp_path see only their files.
    """
    profile = tmp_path_factory.mktemp("profile") / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "owner_chat_id": "1000000001",
                "ops_bot_id": "1000000002",
                "ops_bot_username": "service_bot",
                "mention_bot_usernames": ["service_bot", "another_bot"],
                "own_bot_ids": ["1000000004", "1000000003", "1000000002"],
                "retired_alert_chat_id": "-1000000000201",
                "listing_chat_id": "-1000000000203",
                "muted_forward_chat_ids": ["-1000000000204"],
                "spread_chat_id": "-1000000000101",
                "mac_host": "mac.example",
                "sessions_base_url": "https://mac.example:8443",
                "mac_home": "/Users/owner",
                "google_login_hint": "owner@example.com",
                "repo_roots": [str(tmp_path)],
                "github_users": ["ExampleUser", "ExampleOrg"],
                "git_authors": ["ExampleUser"],
                "oci_ssh_target": "ubuntu@oci.example",
                "oci_ssh_key": "/keys/oci.example",
                "seoyu_root": str(ROOT),
                "kernel_watch_hosts": [],
                "private_work_roots": ["/work/private-org"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SEOYU_PROFILE", str(profile))
    monkeypatch.setenv("SEOYU_ROOT", str(ROOT))
    private = tmp_path_factory.mktemp("private")
    monkeypatch.setenv("SEOYU_PRIVATE", str(private))
