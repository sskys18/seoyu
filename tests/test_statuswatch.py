"""statuswatch.py: crypto provider status pages -> security_batch (oci-gajaeway/ops/statuswatch.py, owner 2026-11-09)."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "oci-gajaeway" / "ops" / "statuswatch.py"


def load(ws: Path):
    spec = importlib.util.spec_from_file_location("statuswatch", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.STATE, m.INBOX, m.LOG = ws / "statuswatch.json", ws / "inbox", ws / "statuswatch.log"
    m.PAGES = {"Blockdaemon": "status.example", "Down": "down.example"}
    return m


def inc(i, name, body=""):
    return {"id": i, "name": name, "impact": "major", "status": "monitoring", "created_at": "2026-10-28T10:46:24Z",
            "incident_updates": [{"body": body}]}


class StatusWatch(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        self.m = load(self.ws)
        self.feed = {"status.example": [inc("a", "Solana RPC degraded")]}

        def incidents(host):
            if host == "down.example":
                raise OSError("unreachable")
            return self.feed[host]
        self.m.incidents = incidents

    def batches(self):
        return [json.loads(p.read_text()) for p in sorted(self.m.INBOX.glob("*.json"))] if self.m.INBOX.exists() else []

    def test_first_run_records_backlog_silently(self):
        self.feed["status.example"].append(inc("b", "Validator keys compromised"))
        self.m.main()
        self.assertEqual(self.batches(), [])
        self.assertEqual(json.loads(self.m.STATE.read_text())["seen"]["Blockdaemon"], ["a", "b"])
        self.assertIn("Down: OSError", self.m.LOG.read_text())

    def test_new_security_incident_written_once_and_outages_skipped(self):
        self.m.main()
        self.feed["status.example"] = [inc("c", "Solana Validator Service Incident",
                                           "an unauthorised party used private keys"),
                                       inc("d", "Ethereum archive node outage"), *self.feed["status.example"]]
        self.m.main()
        self.m.main()
        b = self.batches()
        self.assertEqual(len(b), 1)
        self.assertEqual(b[0]["kind"], "security_batch")
        self.assertEqual([i["key"] for i in b[0]["items"]], ["status:status.example:c"])
        self.assertEqual(b[0]["items"][0]["provider"], "Blockdaemon")
        self.assertIn("private keys", b[0]["items"][0]["text"])

    def test_sleep_is_silent_and_each_signal_gets_one_wake_interval(self):
        now = 1_800_000_000
        observations = {name: now - threshold - 1
                        for name, (_, _, threshold) in self.m.MAC_SIGNALS.items()}
        state = {}

        self.assertEqual(self.m.update_mac_signals(state, observations, now, online=False), [])
        self.assertEqual(self.m.update_mac_signals(state, observations, now + 3600, online=False), [])
        self.assertEqual(self.m.health_problems(state, now + 3600), [])
        self.assertNotIn("Mac offline", " ".join(state["mac_changes"]))

        expected_grace = {"ai-work": 60 * 60, "sessions-events": 5 * 60,
                          "gjc-search": 25, "youtube-collab": 30 * 60, "daily": 18 * 60 * 60}
        self.assertEqual(self.m.MAC_WAKE_GRACE_SECONDS, expected_grace)
        wake = now + 3601
        self.assertEqual(self.m.update_mac_signals(state, observations, wake, online=True), [])
        self.assertNotIn("mac_offline_since", state)
        for name, grace in self.m.MAC_WAKE_GRACE_SECONDS.items():
            self.assertEqual(state["mac_signals"][name]["wake_grace_until"], wake + grace)

        grace_groups = {}
        for name, (label, _, _) in self.m.MAC_SIGNALS.items():
            grace = self.m.MAC_WAKE_GRACE_SECONDS[name]
            grace_groups.setdefault(grace, []).append(label)
        for grace, labels in sorted(grace_groups.items()):
            changes = self.m.update_mac_signals(state, observations, wake + grace + 1, online=True)
            self.assertEqual(len(changes), len(labels))
            for label in labels:
                self.assertTrue(any(change.startswith(f"NEW Mac signal stale: {label} ") for change in changes))
            active = {line.split("Mac signal stale: ", 1)[1].split(" (", 1)[0]
                      for line in self.m.health_problems(state, wake + grace + 1)}
            self.assertEqual(active, {label for elapsed, group in grace_groups.items() if elapsed <= grace
                                      for label in group})

    def test_sleep_alone_does_not_recover_a_reported_signal(self):
        now = 1_800_000_000
        observations = {name: now - threshold - 1
                        for name, (_, _, threshold) in self.m.MAC_SIGNALS.items()}
        state = {}
        initial = self.m.update_mac_signals(state, observations, now, online=True)
        self.assertEqual(len(initial), len(self.m.MAC_SIGNALS))

        self.assertEqual(self.m.update_mac_signals(state, observations, now + 1, online=False), [])
        self.assertEqual(self.m.health_problems(state, now + 1), [])
        self.assertEqual(self.m.update_mac_signals(state, observations, now + 2, online=True), [])
        self.assertEqual(self.m.health_problems(state, now + 2), [])

        after_all_grace = now + 2 + max(self.m.MAC_WAKE_GRACE_SECONDS.values()) + 1
        self.assertEqual(self.m.update_mac_signals(state, observations, after_all_grace, online=True), [])
        self.assertEqual(len(self.m.health_problems(state, after_all_grace)), len(self.m.MAC_SIGNALS))

    def test_wake_grace_covers_a_signal_that_becomes_stale_after_wake(self):
        wake = 1_800_000_000
        observations = {name: wake - threshold + 1 if name == "gjc-search" else wake
                        for name, (_, _, threshold) in self.m.MAC_SIGNALS.items()}
        state = {"mac_offline_since": wake - 3600}

        self.assertEqual(self.m.update_mac_signals(state, observations, wake, online=True), [])
        grace = self.m.MAC_WAKE_GRACE_SECONDS["gjc-search"]
        self.assertEqual(state["mac_signals"]["gjc-search"]["wake_grace_until"], wake + grace)
        self.assertEqual(self.m.update_mac_signals(state, observations, wake + 2, online=True), [])

        changes = self.m.update_mac_signals(state, observations, wake + grace + 1, online=True)
        self.assertEqual(len(changes), 1)
        self.assertTrue(changes[0].startswith("NEW Mac signal stale: GJC search relay "))

    def test_unknown_tailnet_status_reports_stale_signals_without_wake_grace(self):
        now = 1_800_000_000
        observations = {name: now - threshold - 1
                        for name, (_, _, threshold) in self.m.MAC_SIGNALS.items()}
        state = {}
        self.m.update_mac_signals(state, observations, now, online=False)

        changes = self.m.update_mac_signals(state, observations, now + 1, online=None)
        self.assertEqual(len(changes), len(self.m.MAC_SIGNALS))
        self.assertTrue(all(change.startswith("NEW Mac signal stale:") for change in changes))
        self.assertNotIn("mac_offline_since", state)
        self.assertTrue(all("wake_grace_until" not in record for record in state["mac_signals"].values()))

    def test_only_actual_signal_recovery_clears_a_stale_alert(self):
        now = 1_800_000_000
        stale = {name: now - threshold - 1
                 for name, (_, _, threshold) in self.m.MAC_SIGNALS.items()}
        state = {}
        self.m.update_mac_signals(state, stale, now, online=True)
        self.m.update_mac_signals(state, stale, now + 1, online=False)

        wake = now + 2
        fresh = {name: wake for name in self.m.MAC_SIGNALS}
        changes = self.m.update_mac_signals(state, fresh, wake, online=True)
        self.assertEqual(len(changes), len(self.m.MAC_SIGNALS))
        self.assertTrue(all(change.startswith("CLEARED Mac signal recovered:") for change in changes))

    def test_legacy_sleep_transition_notices_are_discarded(self):
        state = {"mac_changes": ["NEW Mac offline (asleep or no network) since 12/13 01:00 KST; Mac signals paused",
                                 "CLEARED Mac back online at 12/13 02:00 KST (offline since 12/13 01:00 KST)",
                                 "NEW Mac signal stale: AI-work push (threshold 90m)"]}
        self.m.save_state = lambda value: None

        self.assertEqual(self.m.take_mac_changes(state), ["NEW Mac signal stale: AI-work push (threshold 90m)"])
        self.assertEqual(state["mac_changes"], [])


if __name__ == "__main__":
    unittest.main()
