import contextlib
import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from workspace.digest.run_digest import (
    DeliveryUncertainError,
    NotDueError,
    NotPreparedError,
    commit_prepared,
    get_entry,
    main,
    prepare,
    scheduled_slot,
)


class RunDigestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.ledger = self.root / "ledger.sqlite3"
        self.now = datetime(2026, 12, 14, 23, 5, tzinfo=UTC)

    def tearDown(self):
        self.temporary.cleanup()

    def write_json(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def write_config(self, feeds):
        configured_feeds = []
        for feed in feeds:
            feed_path = self.root / feed["path"]
            feed_path.write_text(json.dumps(feed["content"]), encoding="utf-8")
            configured_feeds.append(
                {"source_id": feed["source_id"], "path": feed["path"]}
            )
        return self.write_json("config.json", {"feeds": configured_feeds})

    def sample_config(self):
        return self.write_config(
            [
                {
                    "source_id": "alpha",
                    "path": "alpha.json",
                    "content": [
                        {
                            "id": "alpha-1",
                            "title": "A story",
                            "url": "https://news.invalid/item?utm_source=feed&id=7&access_token=not-for-ledger#part",
                            "summary": "A sanitized summary",
                            "private_payload": "must-not-be-copied",
                        },
                        {
                            "id": "alpha-1",
                            "title": "A duplicate variant",
                            "url": "https://news.invalid/item?id=7",
                        },
                    ],
                },
                {
                    "source_id": "beta",
                    "path": "beta.json",
                    "content": {
                        "items": [
                            {
                                "id": "beta-9",
                                "title": "The same story",
                                "url": "http://news.invalid/item?id=7&fbclid=tracking",
                                "summary": "Another summary",
                                "secret": "must-not-be-copied",
                            }
                        ]
                    },
                },
            ]
        )

    def test_slot_uses_asia_seoul_for_aware_and_naive_times(self):
        slot = scheduled_slot(datetime(2026, 12, 14, 23, 5, tzinfo=UTC))
        self.assertEqual(slot.isoformat(), "2026-12-15T08:01:00+09:00")
        naive = scheduled_slot(datetime(2026, 12, 15, 7, 0))
        self.assertEqual(naive.isoformat(), "2026-12-15T08:01:00+09:00")

    def test_prepare_deduplicates_source_items_and_stories_without_copying_unknown_fields(
        self,
    ):
        entry = prepare(self.sample_config(), self.ledger, now=self.now)
        self.assertEqual(entry.status, "prepared")
        self.assertEqual(entry.payload["timezone"], "Asia/Seoul")
        self.assertEqual(len(entry.payload["stories"]), 1)
        story = entry.payload["stories"][0]
        self.assertEqual(story["sources"], ["alpha", "beta"])
        self.assertEqual(story["url"], "https://news.invalid/item?id=7")
        serialized = json.dumps(entry.payload)
        self.assertNotIn("must-not-be-copied", serialized)
        self.assertNotIn("access_token", serialized)
        self.assertNotIn("fbclid", serialized)

    def test_deduplicated_payload_is_stable_across_feed_order(self):
        first = self.write_config(
            [
                {
                    "source_id": "zeta",
                    "path": "zeta.json",
                    "content": [
                        {
                            "title": "Headline",
                            "url": "https://news.invalid/a",
                            "summary": "z",
                        }
                    ],
                },
                {
                    "source_id": "alpha",
                    "path": "alpha.json",
                    "content": [
                        {
                            "title": "Headline revised",
                            "url": "http://news.invalid/a/",
                            "summary": "a",
                        }
                    ],
                },
            ]
        )
        first_entry = prepare(first, self.ledger, now=self.now)
        other_ledger = self.root / "other.sqlite3"
        reversed_config = self.write_config(
            [
                {
                    "source_id": "alpha",
                    "path": "alpha.json",
                    "content": [
                        {
                            "title": "Headline revised",
                            "url": "http://news.invalid/a/",
                            "summary": "a",
                        }
                    ],
                },
                {
                    "source_id": "zeta",
                    "path": "zeta.json",
                    "content": [
                        {
                            "title": "Headline",
                            "url": "https://news.invalid/a",
                            "summary": "z",
                        }
                    ],
                },
            ]
        )
        second_entry = prepare(reversed_config, other_ledger, now=self.now)
        self.assertEqual(first_entry.payload, second_entry.payload)
        self.assertEqual(
            first_entry.payload["stories"][0]["sources"], ["alpha", "zeta"]
        )

    def test_prepare_resumes_original_payload_even_if_feed_changes(self):
        config = self.sample_config()
        first = prepare(config, self.ledger, now=self.now)
        (self.root / "alpha.json").write_text(
            json.dumps([{"title": "Changed feed"}]), encoding="utf-8"
        )
        resumed = prepare(config, self.ledger, now=self.now)
        self.assertEqual(resumed, first)

    def test_concurrent_prepare_owners_resume_the_same_ledger_entry(self):
        config = self.sample_config()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(prepare, config, self.ledger, self.now)
            second = pool.submit(prepare, config, self.ledger, self.now)
            first_entry = first.result(timeout=5)
            second_entry = second.result(timeout=5)
        self.assertEqual(first_entry, second_entry)
        self.assertEqual(first_entry.status, "prepared")

    def test_commit_confirms_once_and_sent_slot_is_idempotent(self):
        prepared = prepare(self.sample_config(), self.ledger, now=self.now)
        calls = []

        def provider(payload, idempotency_key):
            calls.append((payload, idempotency_key))
            return True

        sent = commit_prepared(self.ledger, prepared.slot, provider, now=self.now)
        repeated = commit_prepared(self.ledger, prepared.slot, provider, now=self.now)
        self.assertEqual(sent.status, "sent")
        self.assertEqual(repeated, sent)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], prepared.idempotency_key)

    def test_provider_exception_marks_uncertain_and_blocks_retries_without_leaking_error(
        self,
    ):
        prepared = prepare(self.sample_config(), self.ledger, now=self.now)
        calls = []

        def failing_provider(payload, idempotency_key):
            calls.append(idempotency_key)
            raise RuntimeError("secret-provider-response")

        with self.assertRaises(DeliveryUncertainError) as raised:
            commit_prepared(self.ledger, prepared.slot, failing_provider, now=self.now)
        self.assertNotIn("secret-provider-response", str(raised.exception))
        self.assertEqual(get_entry(self.ledger, prepared.slot).status, "uncertain")
        with self.assertRaises(DeliveryUncertainError):
            commit_prepared(self.ledger, prepared.slot, failing_provider, now=self.now)
        self.assertEqual(len(calls), 1)

    def test_unconfirmed_provider_result_is_uncertain(self):
        prepared = prepare(self.sample_config(), self.ledger, now=self.now)
        with self.assertRaises(DeliveryUncertainError):
            commit_prepared(
                self.ledger, prepared.slot, lambda payload, key: False, now=self.now
            )
        self.assertEqual(get_entry(self.ledger, prepared.slot).status, "uncertain")

    def test_commit_before_scheduled_slot_does_not_claim_or_invoke_provider(self):
        prepared = prepare(self.sample_config(), self.ledger, now=self.now)
        early = datetime(2026, 12, 14, 22, 59, tzinfo=UTC)
        calls = []
        with self.assertRaises(NotDueError):
            commit_prepared(
                self.ledger,
                prepared.slot,
                lambda payload, key: calls.append(key) or True,
                now=early,
            )
        self.assertEqual(calls, [])
        self.assertEqual(get_entry(self.ledger, prepared.slot).status, "prepared")

    def test_commit_requires_prepared_slot(self):
        with self.assertRaises(NotPreparedError):
            commit_prepared(
                self.ledger, "2026-12-15T08:01+09:00", lambda payload, key: True
            )

    def test_concurrent_commit_owner_cannot_duplicate_in_flight_delivery(self):
        prepared = prepare(self.sample_config(), self.ledger, now=self.now)
        provider_started = threading.Event()
        release_provider = threading.Event()
        provider_calls = []

        def blocking_provider(payload, idempotency_key):
            provider_calls.append(idempotency_key)
            provider_started.set()
            if not release_provider.wait(timeout=5):
                raise RuntimeError("synthetic provider timeout")
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                commit_prepared, self.ledger, prepared.slot, blocking_provider, self.now
            )
            self.assertTrue(provider_started.wait(timeout=5))
            try:
                with self.assertRaises(DeliveryUncertainError):
                    commit_prepared(
                        self.ledger,
                        prepared.slot,
                        lambda payload, key: provider_calls.append("duplicate") or True,
                        now=self.now,
                    )
            finally:
                release_provider.set()
            self.assertEqual(first.result(timeout=5).status, "sent")
        self.assertEqual(provider_calls, [prepared.idempotency_key])

    def test_cli_failure_does_not_print_malformed_feed_payload(self):
        config = self.root / "broken.json"
        config.write_text('{"feeds": ["secret-feed-content"]', encoding="utf-8")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = main([str(config), "--ledger", str(self.ledger)])
        self.assertEqual(result, 2)
        self.assertNotIn("secret-feed-content", stdout.getvalue() + stderr.getvalue())
        self.assertIn("feed contents were not logged", stderr.getvalue())

    def test_cli_prepares_locally_without_sending(self):
        config = self.sample_config()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = main([str(config), "--ledger", str(self.ledger)])
        self.assertEqual(result, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("prepared slot=", stdout.getvalue())
        self.assertNotIn("A story", stdout.getvalue())
        slot = stdout.getvalue().split("slot=", 1)[1].split()[0]
        self.assertEqual(get_entry(self.ledger, slot).status, "prepared")


if __name__ == "__main__":
    unittest.main()
