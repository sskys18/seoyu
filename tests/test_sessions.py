"""sessions.py event filter and close guard (owner 2026-11-17)."""
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "oci-gajaeway" / "ops" / "sessions.py"


def load(ws: Path):
    spec = importlib.util.spec_from_file_location("sessions", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.WATCH, m.WATCH_LOCK, m.OPENED = str(ws / "watch.json"), str(ws / "watch.lock"), str(ws / "opened.json")
    m.calls = []
    m.call = lambda path, body=None: m.calls.append((path, body)) or {}
    return m


class Sessions(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        self.m = load(self.ws)
        self.m.save_watch({"w1:p1"})

    def event(self, status, prev):
        item = {"pane": "w1:p1", "status": status, "prev": prev, "ts": "t"}
        sys.stdin = type("S", (), {"buffer": io.BytesIO(json.dumps(item).encode())})()
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                self.m.event()
        finally:
            sys.stdin = sys.__stdin__
        return out.getvalue()

    def test_late_start_idle_keeps_watch(self):
        for prev in (None, "unknown"):
            self.assertEqual(self.event("idle", prev), "")
            self.assertEqual(self.m.load_watch(), {"w1:p1"})

    def test_done_reports_and_unwatches(self):
        self.assertIn('"status":"done"', self.event("done", "working"))
        self.assertEqual(self.m.load_watch(), set())

    def test_working_idle_reports_and_unwatches(self):
        # herdr shows idle instead of done when the pane was seen while finishing (w46, 12-03)
        self.assertIn('"status":"idle"', self.event("idle", "working"))
        self.assertEqual(self.m.load_watch(), set())

    def test_gone_drops_opened_record_even_unwatched(self):
        self.m.record_opened("w2:p1", "w2")
        item = {"pane": "w2:p1", "status": "GONE", "prev": "idle", "ts": "t"}
        sys.stdin = type("S", (), {"buffer": io.BytesIO(json.dumps(item).encode())})()
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                self.m.event()
        finally:
            sys.stdin = sys.__stdin__
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(self.m.load_opened(), {})

    def test_blocked_reports_and_keeps_watch(self):
        self.assertIn("blocked", self.event("blocked", "working"))
        self.assertEqual(self.m.load_watch(), {"w1:p1"})

    def test_close_opened_workspace(self):
        self.m.record_opened("w1:p1", "w1")
        self.assertEqual(self.m.close("w1:p1"), "w1")
        self.assertEqual(self.m.calls, [("/api/workspace/close", {"workspace_id": "w1"})])
        self.assertEqual(self.m.load_opened(), {})
        self.assertEqual(self.m.load_watch(), set())

    def test_close_refuses_owner_workspace(self):
        with self.assertRaises(SystemExit):
            self.m.close("w9:p1")
        self.assertEqual(self.m.calls, [])


if __name__ == "__main__":
    unittest.main()
