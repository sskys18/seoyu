"""Read-only health checks for SilverBullet and Telegram freshness."""
import http.server
import json
import re
import subprocess
import threading
from pathlib import Path

import pytest

HEALTH = Path(__file__).resolve().parents[1] / "oci-gajaeway/ops/health.sh"
SOURCE = HEALTH.read_text()
SITE = re.search(r"^site_health\(\) \{\n.*?^\}\n", SOURCE, re.S | re.M).group()
TELEGRAM = re.search(r"^telegram_age_problem\(\) \{\n.*?^\}\n", SOURCE, re.S | re.M).group()


@pytest.fixture
def origin():
    class Handler(http.server.BaseHTTPRequestHandler):
        status = 200

        def do_GET(self):
            self.send_response(self.status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield Handler, f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()
    thread.join()
    server.server_close()


def check(state, url):
    return subprocess.run(["bash", "-c", SITE + 'site_health "$@"', "_", str(state), url],
                          capture_output=True, text=True, check=True).stdout.splitlines()


def test_committed_state_and_origin(origin, tmp_path):
    handler, url = origin
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"phase": "committed", "committed": "generation"}))
    assert check(state, url) == []
    for status in (301, 404, 503):
        handler.status = status
        assert check(state, url) == ["PROBLEM blog origin unavailable or not HTTP 200"]
    assert check(state, "http://127.0.0.1:1/") == ["PROBLEM blog origin unavailable or not HTTP 200"]


@pytest.mark.parametrize("payload", [None, "{", "[]", '{"phase":"pending","committed":"g"}',
                                      '{"phase":"committed","committed":null}', '{"phase":"committed"}'])
def test_bad_or_missing_state(origin, tmp_path, payload):
    state = tmp_path / "state.json"
    if payload is not None:
        state.write_text(payload)
    assert check(state, origin[1]) == ["PROBLEM blog publication state unavailable or uncommitted"]


def test_state_and_origin_failures_are_both_reported(tmp_path):
    assert check(tmp_path / "missing.json", "http://127.0.0.1:1/") == [
        "PROBLEM blog publication state unavailable or uncommitted",
        "PROBLEM blog origin unavailable or not HTTP 200",
    ]


def test_telegram_query_failure_and_empty_are_not_fresh():
    for mock in ('return 1', 'echo ""', 'echo 45', 'echo 44'):
        script = 'D=x; now=100; sqlite3() { ' + mock + '; }; ' + TELEGRAM + 'telegram_age_problem 10'
        result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, check=True).stdout.strip()
        expected = ('PROBLEM Telegram message age unavailable' if mock in ('return 1', 'echo ""') else
                    'PROBLEM no new Telegram messages for 45+ min' if mock == 'echo 45' else '')
        assert result == expected
