"""Mac signal freshness transitions and the inventory receiver's daily marker."""
import importlib.util
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRATCH = ROOT / "evidence" / "fix-261127"
STATUSWATCH = ROOT / "oci-gajaeway" / "ops" / "statuswatch.py"
INVENTORY_RECV = ROOT / "oci-gajaeway" / "ops" / "inventory-recv.sh"
SESSIONS_RECV = ROOT / "oci-gajaeway" / "ops" / "sessions-event-recv.sh"
YOUTUBE_RECV = ROOT / "oci-gajaeway" / "ops" / "youtube-collab-recv.sh"


def load_statuswatch():
    spec = importlib.util.spec_from_file_location("statuswatch_mac_signal_test", STATUSWATCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MacSignalFreshness(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.statuswatch = load_statuswatch()
        self.statuswatch.STATE = self.root / "statuswatch.json"

    def tearDown(self):
        self.temp.cleanup()

    def test_sustained_provider_unavailability_is_distinct_and_clears_only_on_success(self):
        m = self.statuswatch
        state = {"seen": {"Kraken": ["incident"]}}
        m.update_page_coverage(state, "Kraken", False, 100)
        m.update_page_coverage(state, "Kraken", False, 100 + m.PAGE_OUTAGE_SECONDS - 1)
        self.assertEqual(state["mac_changes"], [])
        m.update_page_coverage(state, "Kraken", False, 100 + m.PAGE_OUTAGE_SECONDS)
        m.update_page_coverage(state, "Kraken", False, 100 + m.PAGE_OUTAGE_SECONDS + 10)
        self.assertEqual(state["mac_changes"], ["NEW status provider unavailable: Kraken"])
        self.assertEqual(m.health_problems(state), ["PROBLEM status provider unavailable: Kraken"])
        self.assertEqual(state["seen"]["Kraken"], ["incident"])
        m.update_page_coverage(state, "Kraken", True, 5000)
        self.assertEqual(state["mac_changes"][-1], "CLEARED status provider available: Kraken")
        self.assertEqual(m.health_problems(state), [])

    def test_fresh_stale_ongoing_recovered_daily_marker(self):
        m = self.statuswatch
        state = {"seen": {}}
        start = 1_800_000_000
        daily_threshold = m.MAC_SIGNALS["daily"][2]
        observations = {name: start for name in m.MAC_SIGNALS}

        self.assertEqual(m.update_mac_signals(state, observations, start), [])
        self.assertEqual(m.health_problems(state), [])

        now = start + daily_threshold
        observations.update({name: now for name in observations if name != "daily"})
        self.assertEqual(m.update_mac_signals(state, observations, now), [])

        now += 1
        observations.update({name: now for name in observations if name != "daily"})
        first = m.update_mac_signals(state, observations, now)
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0].startswith("NEW Mac signal stale: daily completion marker"))
        self.assertEqual(len(m.health_problems(state)), 1)
        self.assertEqual(m.take_mac_changes(state), first)

        now += 1800
        observations.update({name: now for name in observations if name != "daily"})
        self.assertEqual(m.update_mac_signals(state, observations, now), [])
        self.assertEqual(m.take_mac_changes(state), [])

        observations["daily"] = now
        recovered = m.update_mac_signals(state, observations, now)
        self.assertEqual(len(recovered), 1)
        self.assertTrue(recovered[0].startswith("CLEARED Mac signal recovered: daily completion marker"))
        self.assertEqual(m.health_problems(state), [])
        self.assertEqual(m.take_mac_changes(state), recovered)

    def test_sleep_is_quiet_and_lasting_staleness_reports_after_wake_grace(self):
        m = self.statuswatch
        state = {"seen": {}}
        start = 1_800_000_000
        obs = {name: start for name in m.MAC_SIGNALS}
        self.assertEqual(m.update_mac_signals(state, obs, start, online=True), [])
        now = start + 7200
        self.assertEqual(m.update_mac_signals(state, obs, now, online=False), [])
        self.assertEqual(m.update_mac_signals(state, obs, now + 900, online=False), [])
        self.assertEqual(m.health_problems(state), [])
        now += 1800
        obs.update({name: now for name in obs if name != "sessions-events"})
        self.assertEqual(m.update_mac_signals(state, obs, now, online=True), [])
        self.assertEqual(m.health_problems(state, now), [])
        now += m.MAC_WAKE_GRACE_SECONDS["sessions-events"]
        obs.update({name: now for name in obs if name != "sessions-events"})
        stale = m.update_mac_signals(state, obs, now, online=True)
        self.assertEqual(len(stale), 1)
        self.assertTrue(stale[0].startswith("NEW Mac signal stale: sessions-events receiver"))
        # it recovers later: its reported staleness clears
        obs["sessions-events"] = now + 60
        self.assertEqual(m.update_mac_signals(state, obs, now + 60, online=True),
                         [f"CLEARED Mac signal recovered: sessions-events receiver at {m.kst_time(now + 60)}"])
        self.assertEqual(m.health_problems(state), [])

    def test_unknown_tailscale_state_reports_signals_as_before(self):
        m = self.statuswatch
        state = {"seen": {}}
        start = 1_800_000_000
        obs = {name: start for name in m.MAC_SIGNALS}
        m.update_mac_signals(state, obs, start, online=None)
        stale = m.update_mac_signals(state, obs, start + 7200, online=None)
        self.assertTrue(stale and all(s.startswith("NEW Mac signal stale") for s in stale))

    def test_daily_marker_survives_partial_morning_run_until_retry(self):
        # marker pushed 06:28 day N; day N+1 06:00 run is partial, so the next push follows the 12:05 retry,
        # whose three jobs may take up to 90 minutes each (12-05 false alert at 26 hours)
        threshold = self.statuswatch.MAC_SIGNALS["daily"][2]
        self.assertGreater(threshold, (24 + 12 - 6) * 3600 + 5 * 60 + 3 * 90 * 60 - 28 * 60)

    def test_daily_marker_uses_existing_inventory_receiver_without_overwriting_inventory(self):
        inventory_dir = self.root / "inventory"
        env = {**os.environ, "INVENTORY_DIR": str(inventory_dir)}
        inventory = {
            "host": "mac",
            "collected": 1_800_000_000,
            "os": {"version": "15.0"},
            "apps": [],
            "brew": {"formula": {}, "cask": {}},
        }
        result = subprocess.run(["bash", str(INVENTORY_RECV)], input=json.dumps(inventory), text=True,
                                capture_output=True, env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        inventory_path = inventory_dir / "mac.json"
        self.assertEqual(json.loads(inventory_path.read_text()), inventory)

        marker = {"kind": "daily-completion", "date": "2026-11-27",
                  "jobs": {"daily": "ok", "update": "failed", "mo": "ok"}}
        result = subprocess.run(["bash", str(INVENTORY_RECV)], input=json.dumps(marker), text=True,
                                capture_output=True, env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        marker_path = inventory_dir / "mac-daily.json"
        self.assertEqual(json.loads(marker_path.read_text()), marker)
        self.assertEqual(stat.S_IMODE(marker_path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(inventory_path.read_text()), inventory)

    def test_daily_marker_rejects_unknown_job_status(self):
        marker = {"kind": "daily-completion", "date": "2026-11-27",
                  "jobs": {"daily": "ok", "update": "pending", "mo": "ok"}}
        env = {**os.environ, "INVENTORY_DIR": str(self.root / "inventory")}
        result = subprocess.run(["bash", str(INVENTORY_RECV)], input=json.dumps(marker), text=True,
                                capture_output=True, env=env, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.root / "inventory" / "mac-daily.json").exists())

    def test_existing_receivers_refresh_periodic_mac_signals(self):
        receiver_home = self.root / "receiver-home"
        signal_dir = receiver_home / ".gajaeway" / "workspace" / "data" / "mac-signals"
        receiver_home.mkdir()
        for receiver, signal, payload in ((SESSIONS_RECV, "sessions-events", '{"kind":"heartbeat"}\n'),
                                          (YOUTUBE_RECV, "youtube-collab", "YTCOLLAB-HEARTBEAT\n")):
            result = subprocess.run(["bash", str(receiver)], input=payload, text=True,
                                    capture_output=True, env={**os.environ, "HOME": str(receiver_home)},
                                    check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((signal_dir / signal).is_file())


if __name__ == "__main__":
    unittest.main()
