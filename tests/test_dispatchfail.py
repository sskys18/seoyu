import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "oci-gajaeway" / "ops" / "dispatchfail.py"
SCRATCH = ROOT / "evidence" / "test-dispatchfail"

EV_QUOTA_A = "834311a1-b691-420f-bf84-50491127b7ad"
EV_QUOTA_B = "acbcc455-e78c-461c-85d6-4d6115edadfb"
EV_OTHER = "e8c8222e-495a-47ce-a1cb-f33416ba849c"
EV_BIND = "0a9ccc02-8314-4923-b219-b420632c7f19"

BIND_DETAIL = ('dispatch phase failed (executor_failed): {"class":"GjcCliUnavailableError","code":"broker_unavailable",'
               '"cause":"timeout","frame":"request"} {"phase":"bind","operation":"bind","sessionId":null,"attempt":1}')
TURN_DETAIL = ('dispatch phase failed (authoring_turn_failed): {"class":"SessionTerminalError","step":"status"} '
               '{"phase":"request","sessionId":"s1","attempt":1}')


def fail(at, ev, code="authoring_turn_failed"):
    return f"Dec 02 gajaeway-gateway[1]: {at} error monitor dispatch failed ({code}): events {ev}\n"


def turn(at, error):
    return json.dumps({"type": "message", "timestamp": at, "message": {"role": "assistant", "stopReason": "error", "errorMessage": error}})


class DispatchFail(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.sessions = Path(self.temp.name) / "sessions" / "v2-x"
        self.sessions.mkdir(parents=True)
        self.db = Path(self.temp.name) / "gateway.db"
        with sqlite3.connect(self.db) as db:
            db.execute("create table monitor_failures (event_id text, code text, detail text, failed_at text)")
            db.execute("create table authored_outputs (event_id text, output_text text, authored_at text)")
            db.execute("create table monitor_events (event_id text, monitor_id text, payload_json text, fired_at text, stage text,"
                       " updated_at text)")
            db.execute("create table monitors (monitor_id text, channel_target_json text)")
            db.execute("insert into monitors values ('m1', '{\"origin\":{}}'), ('mem', null)")

    def event(self, ev, stage, fired_at, keys, monitor="m1", field="reply_key"):
        payload = json.dumps({"kind": "owner_reply_batch", "items": [{field: k} for k in keys]})
        with sqlite3.connect(self.db) as db:
            db.execute("insert into monitor_events (event_id, monitor_id, payload_json, fired_at, stage) values (?, ?, ?, ?, ?)", (ev, monitor, payload, fired_at, stage))

    def record(self, ev, detail, failed_at, authored_at=None):
        with sqlite3.connect(self.db) as db:
            db.execute("insert into monitor_failures values (?, 'x', ?, ?)", (ev, detail, failed_at))
            if authored_at:
                db.execute("insert into authored_outputs values (?, '[SILENT]', ?)", (ev, authored_at))

    def tearDown(self):
        self.temp.cleanup()

    def run_split(self, journal, turns):
        (self.sessions / "s.jsonl").write_text("\n".join(turns) + "\n")
        r = subprocess.run([sys.executable, str(SCRIPT), str(self.sessions.parent), str(self.db)], input=journal,
                           capture_output=True, text=True, check=True)
        return r.stdout.split()

    def test_usage_limit_failures_collapse_to_one_line(self):
        out = self.run_split(
            fail("2026-12-02T04:09:44.891Z", EV_QUOTA_A) + fail("2026-12-02T04:19:03.818Z", EV_QUOTA_B)
            + fail("2026-12-02T04:19:03.818Z", EV_QUOTA_B),
            [turn("2026-12-02T04:09:44.742Z", "Codex error event: The usage limit has been reached (code=usage_limit_reached)"),
             turn("2026-12-02T04:19:03.721Z", "You have hit your ChatGPT usage limit (pro plan). Try again in ~10 min.")])
        self.assertEqual(out, ["usage_limit"])

    def test_usage_limit_failure_authored_after_cooldown_is_not_reported(self):
        journal = fail("2026-12-05T08:42:26.471Z", EV_QUOTA_A) + fail("2026-12-05T08:55:25.170Z", EV_QUOTA_B)
        limits = [turn("2026-12-05T08:42:26.300Z", "usage_limit_reached"), turn("2026-12-05T08:55:25.000Z", "usage_limit_reached")]
        self.record(EV_QUOTA_A, TURN_DETAIL, "2026-12-05T08:42:26.468Z", "2026-12-05T09:58:15.319Z")
        self.assertEqual(self.run_split(journal, limits), ["usage_limit"])
        self.record(EV_QUOTA_B, TURN_DETAIL, "2026-12-05T08:55:25.163Z", "2026-12-05T09:58:15.400Z")
        self.assertEqual(self.run_split(journal, limits), [])

    def test_coalesced_repeat_uses_its_last_time(self):
        journal = (fail("2026-12-05T08:42:26.471Z", EV_QUOTA_A)
                   + fail("2026-12-05T08:52:48.839Z", EV_QUOTA_A + " x1 (identical, first=2026-12-05T08:42:26.471Z"
                          " last=2026-12-05T08:43:52.733Z)"))
        limits = [turn("2026-12-05T08:42:26.300Z", "usage_limit_reached"), turn("2026-12-05T08:43:52.600Z", "usage_limit_reached")]
        self.assertEqual(self.run_split(journal, limits), ["usage_limit"])
        self.assertEqual(self.run_split(journal, limits[:1]), ["usage_limit", EV_QUOTA_A])

    def test_other_failures_stay_per_event(self):
        out = self.run_split(
            fail("2026-12-02T03:10:30.326Z", EV_OTHER) + fail("2026-12-02T03:10:35.488Z", EV_OTHER, "authoring_result_unreadable")
            + fail("2026-12-02T04:09:44.891Z", EV_QUOTA_A),
            [turn("2026-12-02T04:09:44.742Z", "Codex error event: The usage limit has been reached (code=usage_limit_reached)"),
             turn("2026-12-02T03:10:30.000Z", "Codex websocket transport error: idle timeout waiting for websocket")])
        self.assertEqual(out, ["usage_limit", EV_OTHER])

    def test_limit_error_after_the_failure_or_too_early_does_not_match(self):
        out = self.run_split(
            fail("2026-12-02T04:09:44.891Z", EV_QUOTA_A) + fail("2026-12-02T04:30:00.000Z", EV_QUOTA_B),
            [turn("2026-12-02T04:09:50.000Z", "(code=usage_limit_reached)"),
             turn("2026-12-02T04:28:00.000Z", "(code=usage_limit_reached)")])
        self.assertEqual(out, [EV_QUOTA_A, EV_QUOTA_B])

    def test_old_session_files_are_not_scanned(self):
        path = self.sessions / "old.jsonl"
        path.write_text(turn("2026-12-02T04:09:44.742Z", "(code=usage_limit_reached)") + "\n")
        old = path.stat().st_mtime - 8 * 3600
        os.utime(path, (old, old))
        out = self.run_split(fail("2026-12-02T04:09:44.891Z", EV_QUOTA_A), [])
        self.assertEqual(out, [EV_QUOTA_A])


    def test_bind_failure_authored_on_retry_is_not_reported(self):
        self.record(EV_BIND, BIND_DETAIL, "2026-12-02T06:40:38.997Z", "2026-12-02T06:45:29.270Z")
        self.assertEqual(self.run_split(fail("2026-12-02T06:40:39.004Z", EV_BIND, "executor_failed"), []), [])

    def test_bind_failure_not_yet_authored_is_reported(self):
        self.record(EV_BIND, BIND_DETAIL, "2026-12-02T06:40:38.997Z")
        self.assertEqual(self.run_split(fail("2026-12-02T06:40:39.004Z", EV_BIND, "executor_failed"), []), [EV_BIND])

    def test_turn_failure_is_reported_even_if_authored_later(self):
        self.record(EV_OTHER, TURN_DETAIL, "2026-12-02T03:10:30.326Z", "2026-12-02T04:00:00.000Z")
        self.assertEqual(self.run_split(fail("2026-12-02T03:10:30.326Z", EV_OTHER), []), [EV_OTHER])

    def test_batch_failure_reemitted_and_authored_is_not_reported(self):
        self.event(EV_OTHER, "failed", "2026-12-03T09:29:14.407Z", ["reply:1:73087"])
        self.event(EV_BIND, "authored_no_delivery", "2026-12-03T11:30:00.000Z", ["reply:1:73087", "reply:1:73099"])
        self.assertEqual(self.run_split(fail("2026-12-03T09:31:29.480Z", EV_OTHER), []), [])

    def test_batch_failure_not_yet_reemitted_is_reported(self):
        self.event(EV_OTHER, "failed", "2026-12-03T09:29:14.407Z", ["reply:1:73087", "reply:1:73088"])
        self.event(EV_BIND, "authored_no_delivery", "2026-12-03T11:30:00.000Z", ["reply:1:73087"])
        self.event(EV_QUOTA_A, "failed", "2026-12-03T11:40:00.000Z", ["reply:1:73088"])
        self.event(EV_QUOTA_B, "delivered", "2026-12-03T11:50:00.000Z", ["reply:1:73088"], monitor="m2")
        self.assertEqual(self.run_split(fail("2026-12-03T09:31:29.480Z", EV_OTHER), []), [EV_OTHER])

    def test_xtrend_candidates_reoffered_and_authored_are_recovered(self):
        with sqlite3.connect(self.db) as db:
            for ev, ids, at, stage in ((EV_OTHER, ["1", "2"], "2026-12-04T01:03:47Z", "failed"),
                                       (EV_BIND, ["2", "1", "9"], "2026-12-04T04:03:00Z", "authored")):
                db.execute("insert into monitor_events (event_id, monitor_id, payload_json, fired_at, stage) values (?, 'm1', ?, ?, ?)",
                           (ev, json.dumps({"kind": "x_trend_batch", "candidates": [{"id": i} for i in ids]}), at, stage))
        self.assertEqual(self.run_split(fail("2026-12-04T01:04:40.997Z", EV_OTHER), []), [])

    def test_non_batch_failure_is_reported(self):
        with sqlite3.connect(self.db) as db:
            db.execute("insert into monitor_events (event_id, monitor_id, payload_json, fired_at, stage) values (?, 'm1', '{}', '2026-12-03T09:00:00Z', 'failed')", (EV_OTHER,))
            db.execute("insert into monitor_events (event_id, monitor_id, payload_json, fired_at, stage) values (?, 'm1', '{}', '2026-12-03T10:00:00Z', 'delivered')", (EV_BIND,))
        self.assertEqual(self.run_split(fail("2026-12-03T09:31:29.480Z", EV_OTHER), []), [EV_OTHER])

    OVERLOAD = ('dispatch phase failed (authoring_turn_failed): {"class":"SessionTerminalError","step":"status",'
                '"outcome":{"kind":"failed","providerCode":"server_is_overloaded","phase":"post_start",'
                '"category":"provider_transport"}} {"phase":"request","sessionId":"s1"}')

    def overload(self, stage, authored_at, detail=None):
        with sqlite3.connect(self.db) as db:
            db.execute("insert into monitor_events (event_id, monitor_id, payload_json, fired_at, stage) values (?, 'm1', '{}', '2026-12-04T00:15:00.000Z', ?)", (EV_OTHER, stage))
        self.record(EV_OTHER, detail or self.OVERLOAD, "2026-12-04T01:21:10.508Z", authored_at)
        return self.run_split(fail("2026-12-04T01:21:10.537Z", EV_OTHER), [])

    def test_provider_overload_delivered_on_retry_is_recovered(self):
        self.assertEqual(self.overload("delivered", "2026-12-04T01:38:46.950Z"), [])

    def test_provider_overload_authored_but_delivery_lost_is_reported(self):
        # 2026-12-04: the retry authored, but delivery to the Reports topic expired (failed_no_retry)
        self.assertEqual(self.overload("failed_no_retry", "2026-12-04T01:38:46.950Z"), [EV_OTHER])

    def test_provider_overload_still_waiting_for_retry_is_reported(self):
        self.assertEqual(self.overload("batched", None), [EV_OTHER])

    def test_non_transport_turn_failure_delivered_later_is_reported(self):
        self.assertEqual(self.overload("delivered", "2026-12-04T01:38:46.950Z", TURN_DETAIL), [EV_OTHER])

    WEDGED = ('dispatch phase failed (session_submission_wedged): {"class":"SessionTerminalError","step":"status",'
              '"code":"internal","terminal":"failed","outcome":{"kind":"failed","providerCode":"internal",'
              '"phase":"submission","category":"agent_runtime","provenance":"agent_failed"}} {"phase":"request","sessionId":"s1"}')

    def test_submission_wedge_replayed_and_authored_is_recovered(self):
        # 2026-12-04 gmail-push: wedged during compaction, session rolled, replay wrote [SILENT]
        self.assertEqual(self.overload("authored_no_delivery", "2026-12-04T01:38:46.950Z", self.WEDGED), [])

    def test_submission_wedge_not_yet_replayed_is_reported(self):
        self.assertEqual(self.overload("batched", None, self.WEDGED), [EV_OTHER])

    def test_submission_wedge_authored_but_delivery_lost_is_reported(self):
        self.assertEqual(self.overload("failed_no_retry", "2026-12-04T01:38:46.950Z", self.WEDGED), [EV_OTHER])

    RELAY = ('dispatch phase failed (authoring_turn_failed): {"class":"RelayRequestTimeoutError","step":"send",'
             '"code":"relay_timeout","frame":"request"} {"phase":"request","sessionId":"s1","attempt":1}')
    PENDING = ('dispatch phase failed (authoring_result_unreadable): {"class":"AuthoringResultUnavailableError",'
               '"code":"output_pending","frame":"#dispatchBatch"} {"phase":"procedure","sessionId":"s1","attempt":2}')

    def test_relay_timeout_then_pending_authored_on_retry_is_recovered(self):
        # 2026-12-04 x-trending-oci: relay_timeout, output_pending twice, authored on the next retry
        self.record(EV_OTHER, self.PENDING, "2026-12-04T01:05:13.253Z")
        self.assertEqual(self.overload("authored_no_delivery", "2026-12-04T02:19:31.741Z", self.RELAY), [])

    EXPIRED = ("delivery cb9e7741-6ae5-48eb-b5c4-48566d9ccee0 expired after 5 attempts: "
               "No_persisted_Telegram_reply_route_for_-1000000000201.292591")

    def test_expired_delivery_redelivered_is_recovered(self):
        # Retry authored, delivery expired, then `gajaeway ops redeliver` delivered it
        self.record(EV_OTHER, self.EXPIRED, "2026-12-04T01:40:01.285Z")
        self.assertEqual(self.overload("delivered", "2026-12-04T01:38:46.950Z"), [])

    def test_expired_delivery_not_redelivered_is_reported(self):
        self.record(EV_OTHER, self.EXPIRED, "2026-12-04T01:40:01.285Z")
        self.assertEqual(self.overload("failed_no_retry", "2026-12-04T01:38:46.950Z"), [EV_OTHER])

    HELLO = ('dispatch phase failed (session_host_unavailable): {"class":"RelayHelloError","step":"attach",'
             '"code":"relay_hello_missing","message":"relay hello did not arrive within 20052ms (stream_open)"} '
             '{"phase":"request","sessionId":"s1","attempt":1}')

    def test_relay_hello_then_bind_timeout_delivered_on_retry_is_recovered(self):
        # 2026-12-05 infra-health: relay_hello_missing at attach, bind timeout, retry authored and delivered
        self.record(EV_OTHER, BIND_DETAIL, "2026-12-04T01:24:22.688Z")
        self.assertEqual(self.overload("delivered", "2026-12-04T01:38:46.950Z", self.HELLO), [])

    def test_relay_hello_not_yet_authored_is_reported(self):
        self.record(EV_OTHER, BIND_DETAIL, "2026-12-04T01:24:22.688Z")
        self.assertEqual(self.overload("failed", None, self.HELLO), [EV_OTHER])

    def test_relay_timeout_not_yet_authored_is_reported(self):
        self.assertEqual(self.overload("failed", None, self.RELAY), [EV_OTHER])

    def watcher(self, ev, stage, fired_at, name):
        with sqlite3.connect(self.db) as db:
            db.execute("insert into monitor_events (event_id, monitor_id, payload_json, fired_at, stage) values (?, 'm1', ?, ?, ?)",
                       (ev, json.dumps({"path": "/ws/data/security-inbox/" + name}), fired_at, stage))

    def test_watcher_file_requeued_and_authored_is_recovered(self):
        self.watcher(EV_OTHER, "failed", "2026-12-03T10:10:19.335Z", "20261203-101017-x.json")
        self.watcher(EV_BIND, "authored_no_delivery", "2026-12-03T10:45:00.000Z", "20261203-101017-x-r.json")
        self.assertEqual(self.run_split(fail("2026-12-03T10:12:11.347Z", EV_OTHER), []), [])

    def test_watcher_file_not_requeued_is_reported(self):
        self.watcher(EV_OTHER, "failed", "2026-12-03T10:10:19.335Z", "20261203-101017-x.json")
        self.watcher(EV_BIND, "authored_no_delivery", "2026-12-03T10:45:00.000Z", "20261203-104500-x.json")
        self.assertEqual(self.run_split(fail("2026-12-03T10:12:11.347Z", EV_OTHER), []), [EV_OTHER])

    def tick(self, ev, stage, fired_at, monitor="mem", authored_at=None, updated_at=None):
        with sqlite3.connect(self.db) as db:
            db.execute("insert into monitor_events values (?, ?, ?, ?, ?, ?)",
                       (ev, monitor, json.dumps({"at": fired_at}), fired_at, stage, updated_at))
            if authored_at:
                db.execute("insert into authored_outputs values (?, '[SILENT]', ?)", (ev, authored_at))

    def memory_failure(self, monitor="mem", detail=None):
        # 2026-12-05 memory-canonicalize: bind timeout, relay_hello_missing, bind timeout, gave up as failed
        self.tick(EV_OTHER, "failed", "2026-12-05T06:40:00.000Z", monitor)
        self.record(EV_OTHER, BIND_DETAIL, "2026-12-05T06:40:59.293Z")
        self.record(EV_OTHER, detail or self.HELLO, "2026-12-05T06:42:04.523Z")
        self.record(EV_OTHER, BIND_DETAIL, "2026-12-05T06:43:52.362Z")
        return fail("2026-12-05T06:43:52.371Z", EV_OTHER, "executor_failed")

    def test_silent_tick_failure_redone_by_next_tick_is_recovered(self):
        journal = self.memory_failure()
        self.tick(EV_BIND, "authored_no_delivery", "2026-12-05T12:40:00.000Z", authored_at="2026-12-05T12:45:00.000Z")
        self.assertEqual(self.run_split(journal, []), [])

    def test_silent_tick_failure_before_next_tick_is_reported(self):
        self.assertEqual(self.run_split(self.memory_failure(), []), [EV_OTHER])

    def test_silent_tick_turn_failure_is_reported_after_next_tick(self):
        journal = self.memory_failure(detail=TURN_DETAIL)
        self.tick(EV_BIND, "authored_no_delivery", "2026-12-05T12:40:00.000Z", authored_at="2026-12-05T12:45:00.000Z")
        self.assertEqual(self.run_split(journal, []), [EV_OTHER])

    def test_channel_monitor_tick_failure_is_reported_after_next_tick(self):
        journal = self.memory_failure(monitor="m1")
        self.tick(EV_BIND, "delivered", "2026-12-05T12:40:00.000Z", monitor="m1", authored_at="2026-12-05T12:45:00.000Z")
        self.assertEqual(self.run_split(journal, []), [EV_OTHER])


    def pending(self, detail, minutes_ago):
        # 2026-12-05 memory-canonicalize 21:40 KST: broker bind timeout, event left `batched` for the gateway retry
        upd = datetime.fromtimestamp(time.time() - minutes_ago * 60, timezone.utc).isoformat().replace("+00:00", "Z")
        self.tick(EV_OTHER, "batched", "2026-12-05T12:40:00.000Z", updated_at=upd)
        self.record(EV_OTHER, detail, upd)
        return self.run_split(fail("2026-12-05T12:41:26.290Z", EV_OTHER, "executor_failed"), [])

    def test_bind_failure_awaiting_gateway_retry_is_not_reported(self):
        self.assertEqual(self.pending(BIND_DETAIL, 5), [])

    def test_bind_failure_stuck_past_grace_is_reported(self):
        self.assertEqual(self.pending(BIND_DETAIL, 150), [EV_OTHER])

    STALE_SEND = ('dispatch phase failed (authoring_turn_failed): {"class":"GjcCliError","step":"send","code":"endpoint_stale",'
                  '"transport":"envelope","frame":"#dispatchBatch"} {"phase":"request","sessionId":"s1","attempt":1}')

    def test_stale_send_awaiting_retry_is_not_reported(self):
        # 2026-12-07 security: endpoint_stale at send, then bind timeout, event `failed` awaiting gateway retry
        self.assertEqual(self.pending(self.STALE_SEND, 5), [])

    def test_stale_send_stuck_past_grace_is_reported(self):
        self.assertEqual(self.pending(self.STALE_SEND, 150), [EV_OTHER])

    def test_stale_status_awaiting_retry_is_reported(self):
        self.assertEqual(self.pending(self.STALE_SEND.replace('"step":"send"', '"step":"status"'), 5), [EV_OTHER])

    def test_turn_failure_awaiting_retry_is_reported(self):
        self.assertEqual(self.pending(TURN_DETAIL, 5), [EV_OTHER])


if __name__ == "__main__":
    unittest.main()
