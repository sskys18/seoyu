import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from workspace.digest.run_digest import prepare


def test_local_spread_feed_reaches_digest_once(tmp_path):
    source = tmp_path / "messages.json"
    feed = tmp_path / "spread.json"
    config = tmp_path / "feeds.json"
    ledger = tmp_path / "ledger.sqlite"
    now = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)
    source.write_text(
        json.dumps(
            [
                {
                    "chatId": f"synthetic-chat-{i}",
                    "messageId": f"synthetic-message-{i}",
                    "timestamp": int(now.timestamp() * 1000) - 60000 + i,
                    "text": "Public notice https://news.example/story?utm_source=private-feed",
                }
                for i in range(5)
            ]
        )
    )
    subprocess.run(
        [
            "node",
            str(Path(__file__).resolve().parents[1] / "oci/tg/feed.mjs"),
            str(source),
            str(feed),
        ],
        check=True,
    )
    config.write_text(
        json.dumps({"feeds": [{"source_id": "telegram", "path": feed.name}]})
    )
    entry = prepare(config, ledger, now)
    assert len(entry.payload["stories"]) == 1
    assert entry.payload["stories"][0]["title"] == "Public notice"
    assert "synthetic-chat" not in json.dumps(entry.payload)
    assert "private-feed" not in json.dumps(entry.payload)
    assert prepare(config, ledger, now) == entry
