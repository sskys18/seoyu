"""Synthetic tests for pure due-slot evaluation."""

import unittest
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from ops.due_slots import Workflow, evaluate_due_slot

SEOUL = ZoneInfo("Asia/Seoul")


class DueSlotMatrixTests(unittest.TestCase):
    def test_daily_0801_asia_seoul_matrix(self):
        workflow = Workflow("cron", schedule="1 8 * * *", timezone="Asia/Seoul")
        start = datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL)

        for day_offset in range(7):
            with self.subTest(day_offset=day_offset):
                now = start + timedelta(days=day_offset, seconds=59)
                decision = evaluate_due_slot(workflow, now)
                self.assertTrue(decision.due)
                self.assertEqual(decision.reason, "cron")
                self.assertEqual(decision.slot, now.replace(second=0))

        utc_now = datetime(2026, 2, 2, 23, 1, tzinfo=UTC)
        converted = evaluate_due_slot(workflow, utc_now)
        self.assertTrue(converted.due)
        self.assertEqual(converted.slot, datetime(2026, 2, 3, 8, 1, tzinfo=SEOUL))

    def test_mon_wed_fri_stars_only_matrix(self):
        workflow = Workflow(
            "cron", schedule="1 8 * * MON,WED,FRI", timezone="Asia/Seoul"
        )
        monday = datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL)
        expected = (True, False, True, False, True, False, False)

        for day_offset, should_be_due in enumerate(expected):
            with self.subTest(day_offset=day_offset):
                now = monday + timedelta(days=day_offset)
                decision = evaluate_due_slot(workflow, now)
                self.assertEqual(decision.due, should_be_due)
                self.assertEqual(
                    decision.reason, "cron" if should_be_due else "not_scheduled_minute"
                )

    def test_non_matching_minute_has_no_backlog(self):
        workflow = Workflow("cron", schedule="1 8 * * *", timezone="Asia/Seoul")
        due_at = datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL)
        missed = datetime(2026, 2, 2, 8, 2, tzinfo=SEOUL)

        self.assertTrue(evaluate_due_slot(workflow, due_at).due)
        decision = evaluate_due_slot(workflow, missed)
        self.assertFalse(decision.due)
        self.assertEqual(decision.reason, "not_scheduled_minute")
        self.assertIsNone(decision.slot)

    def test_last_slot_prevents_replay_and_clock_rollback(self):
        workflow = Workflow("cron", schedule="1 8 * * *", timezone="Asia/Seoul")
        first = datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL)
        slot = evaluate_due_slot(workflow, first).slot
        self.assertIsNotNone(slot)

        replay = evaluate_due_slot(
            workflow, first + timedelta(seconds=20), last_slot=slot
        )
        self.assertFalse(replay.due)
        self.assertEqual(replay.reason, "slot_already_consumed")

        rollback = evaluate_due_slot(
            workflow, first - timedelta(days=1), last_slot=slot
        )
        self.assertFalse(rollback.due)
        self.assertEqual(rollback.reason, "slot_already_consumed")

    def test_dst_repeated_minute_is_two_distinct_absolute_slots(self):
        workflow = Workflow("cron", schedule="30 1 * * *", timezone="America/New_York")
        zone = ZoneInfo("America/New_York")
        first_fold = datetime(2024, 11, 3, 1, 30, tzinfo=zone, fold=0)
        second_fold = datetime(2024, 11, 3, 1, 30, tzinfo=zone, fold=1)

        first = evaluate_due_slot(workflow, first_fold)
        second = evaluate_due_slot(workflow, second_fold, last_slot=first.slot)
        self.assertTrue(first.due)
        self.assertTrue(second.due)
        self.assertEqual(first.slot.fold, 0)
        self.assertEqual(second.slot.fold, 1)
        self.assertNotEqual(first.slot.astimezone(UTC), second.slot.astimezone(UTC))

        replay = evaluate_due_slot(workflow, second_fold, last_slot=second.slot)
        self.assertFalse(replay.due)
        self.assertEqual(replay.reason, "slot_already_consumed")

    def test_dst_nonexistent_minute_does_not_catch_up(self):
        workflow = Workflow("cron", schedule="30 2 * * *", timezone="America/New_York")
        after_jump = datetime(2024, 3, 10, 7, 0, tzinfo=UTC)
        decision = evaluate_due_slot(workflow, after_jump)
        self.assertFalse(decision.due)
        self.assertEqual(decision.reason, "not_scheduled_minute")


class WorkflowGateTests(unittest.TestCase):
    def test_disabled_workflow_and_integration_are_not_due(self):
        now = datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL)
        disabled_workflow = Workflow(
            "cron", enabled=False, schedule="1 8 * * *", timezone="Asia/Seoul"
        )
        disabled_integration = Workflow(
            "cron",
            integration_enabled=False,
            schedule="1 8 * * *",
            timezone="Asia/Seoul",
        )

        self.assertEqual(
            evaluate_due_slot(disabled_workflow, now).reason, "workflow_disabled"
        )
        self.assertEqual(
            evaluate_due_slot(disabled_integration, now).reason,
            "integration_disabled",
        )

    def test_missing_dependencies_block_due_slot(self):
        workflow = Workflow(
            "cron",
            requires={"stars", "credentials"},
            schedule="1 8 * * *",
            timezone="Asia/Seoul",
        )
        decision = evaluate_due_slot(
            workflow,
            datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL),
            available_dependencies={"stars"},
        )
        self.assertFalse(decision.due)
        self.assertEqual(decision.reason, "missing_dependencies")
        self.assertEqual(decision.missing_dependencies, ("credentials",))

    def test_event_workflow_requires_one_new_unconsumed_event(self):
        workflow = Workflow("event", requires={"webhook"})
        now = datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL)

        waiting = evaluate_due_slot(workflow, now, available_dependencies={"webhook"})
        self.assertFalse(waiting.due)
        self.assertEqual(waiting.reason, "awaiting_event")

        event = evaluate_due_slot(
            workflow,
            now,
            available_dependencies={"webhook"},
            event_id="synthetic-1",
        )
        self.assertTrue(event.due)
        self.assertEqual(event.reason, "event")
        self.assertEqual(event.event_id, "synthetic-1")
        self.assertIsNone(event.slot)

        replay = evaluate_due_slot(
            workflow,
            now,
            available_dependencies={"webhook"},
            event_id="synthetic-1",
            consumed_event_ids={"synthetic-1"},
        )
        self.assertFalse(replay.due)
        self.assertEqual(replay.reason, "event_already_consumed")

    def test_inactive_workflow_never_runs(self):
        workflow = Workflow("inactive")
        decision = evaluate_due_slot(
            workflow,
            datetime(2026, 2, 2, 8, 1, tzinfo=SEOUL),
            event_id=None,
        )
        self.assertFalse(decision.due)
        self.assertEqual(decision.reason, "inactive")

    def test_now_must_be_timezone_aware(self):
        workflow = Workflow("event")
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            evaluate_due_slot(workflow, datetime(2026, 2, 2, 8, 1))

    def test_invalid_cron_shape_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "five fields"):
            Workflow("cron", schedule="1 8 * *", timezone="Asia/Seoul")


if __name__ == "__main__":
    unittest.main()
