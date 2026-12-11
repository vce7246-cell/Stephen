import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from runtime.__main__ import tick
from runtime.core.agent_gateway import MockAgentGateway
from runtime.core.clock import utc_text
from runtime.core.contracts_v1 import DeliveryReceiptV1, VERSION
from runtime.database.connection import connect, init_db, require_schema
from runtime.database.repositories import Repository
from runtime.events.inbox import EventInbox
from runtime.scheduler.service import Scheduler, next_scheduled_at


NOW = datetime(2026, 9, 23, 9, 0, tzinfo=timezone.utc)


class RecordingAdapter:
    def __init__(self):
        self.calls = []

    def send(self, delivery):
        self.calls.append(delivery.notification_id)
        return DeliveryReceiptV1(VERSION, delivery.notification_id, delivery.channel,
                                 "delivered", utc_text(NOW), "observed",
                                 "mock-receipt:" + delivery.notification_id)


class RuntimeMvpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.db = connect(self.path)
        init_db(self.db)
        self.repo = Repository(self.db)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def seed(self):
        self.repo.seed_demo(NOW, NOW - timedelta(minutes=1), "Asia/Shanghai", "daily@09:00")

    def test_weekly_schedule_uses_local_weekday_and_advances_after_due_time(self):
        monday_before = datetime(2026, 9, 21, 0, 30, tzinfo=timezone.utc)
        due = next_scheduled_at(monday_before, "weekly@0@09:00", "Asia/Shanghai")
        self.assertEqual(datetime(2026, 9, 21, 9, 0,
                                 tzinfo=ZoneInfo("Asia/Shanghai")), due)
        monday_after = datetime(2026, 9, 21, 2, 0, tzinfo=timezone.utc)
        next_week = next_scheduled_at(monday_after, "weekly@0@09:00", "Asia/Shanghai")
        self.assertEqual(datetime(2026, 9, 28, 9, 0,
                                 tzinfo=ZoneInfo("Asia/Shanghai")), next_week)

    def test_scheduler_enqueues_weekly_occurrence_and_moves_next_run(self):
        self.seed()
        self.db.execute(
            "UPDATE schedules SET expression='weekly@2@17:00',next_run_at=? "
            "WHERE schedule_id='demo-daily-schedule'",
            (utc_text(NOW - timedelta(days=7)),))
        event_ids = Scheduler(self.repo).tick(NOW)
        self.assertEqual(1, len(event_ids))
        event = self.repo.one("event_inbox", "event_id", event_ids[0])
        self.assertEqual("2026-09-23", event["payload_ref"])
        schedule = self.repo.one("schedules", "schedule_id", "demo-daily-schedule")
        self.assertEqual(datetime(2026, 9, 30, 17, 0,
                                  tzinfo=ZoneInfo("Asia/Shanghai")),
                         datetime.fromisoformat(schedule["next_run_at"]).astimezone(ZoneInfo("Asia/Shanghai")))
    def test_scheduler_does_not_fire_weekly_schedule_before_local_time(self):
        self.seed()
        before_local_due = datetime(2026, 9, 21, 0, 30, tzinfo=timezone.utc)
        self.db.execute(
            "UPDATE schedules SET expression='weekly@0@09:00',next_run_at=? "
            "WHERE schedule_id='demo-daily-schedule'",
            (utc_text(before_local_due - timedelta(days=7)),))
        self.assertEqual([], Scheduler(self.repo).tick(before_local_due))
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM event_inbox").fetchone()[0])
        schedule = self.repo.one("schedules", "schedule_id", "demo-daily-schedule")
        self.assertEqual(datetime(2026, 9, 21, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
                         datetime.fromisoformat(schedule["next_run_at"]).astimezone(ZoneInfo("Asia/Shanghai")))
    def test_weekly_schedule_rejects_invalid_expression(self):
        with self.assertRaises(ValueError):
            next_scheduled_at(NOW, "weekly@7@09:00", "Asia/Shanghai")
    def test_schedule_trigger_and_event_persistence(self):
        self.seed()
        ids = Scheduler(self.repo).tick(NOW)
        self.assertEqual(1, len(ids))
        self.assertEqual([], Scheduler(self.repo).tick(NOW))
        self.db.close()
        self.db = connect(self.path)
        require_schema(self.db)
        self.repo = Repository(self.db)
        event = self.repo.one("event_inbox", "event_id", ids[0])
        self.assertEqual("pending", event["processing_status"])
        self.assertEqual("schedule.due", event["event_type"])

    def test_revoked_grant_cannot_trigger(self):
        self.seed()
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='demo-mock-grant'")
        self.assertEqual([], Scheduler(self.repo).tick(NOW))
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM event_inbox").fetchone()[0])

    def test_workflow_transitions_and_repeated_tick(self):
        self.seed()
        agent, adapter = MockAgentGateway(), RecordingAdapter()
        first = tick(self.repo, NOW, agent, adapter)
        self.assertEqual("succeeded", first["processed"][0]["outcome"])
        self.assertEqual(1, len(agent.calls))
        self.assertEqual(1, len(adapter.calls))
        self.assertEqual("delivered", first["notifications"][0]["status"])
        self.assertEqual([], tick(self.repo, NOW, agent, adapter)["processed"])
        self.assertEqual(1, len(agent.calls))
        self.assertEqual(1, len(adapter.calls))

    def test_queued_event_cancelled_when_grant_revoked(self):
        self.seed()
        Scheduler(self.repo).tick(NOW)
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='demo-mock-grant'")
        agent = MockAgentGateway()
        result = tick(self.repo, NOW, agent, RecordingAdapter())
        self.assertEqual("cancelled", result["processed"][0]["outcome"])
        self.assertEqual([], agent.calls)

    def test_agent_exception_has_unknown_effect_and_no_retry(self):
        self.seed()

        class FailingAgent:
            calls = []

            def invoke(self, request):
                self.calls.append(request.invocation_id)
                raise RuntimeError("mock failure after invocation")

        failing = FailingAgent()
        first = tick(self.repo, NOW, failing, RecordingAdapter())
        self.assertEqual("blocked", first["processed"][0]["outcome"])
        second = tick(self.repo, NOW, failing, RecordingAdapter())
        self.assertEqual([], second["processed"])
        self.assertEqual(1, len(failing.calls))

    def test_silent_result_has_no_notification(self):
        self.seed()
        agent, adapter = MockAgentGateway(meaningful=False), RecordingAdapter()
        result = tick(self.repo, NOW, agent, adapter)
        self.assertEqual("succeeded_silent", result["processed"][0]["outcome"])
        self.assertEqual([], adapter.calls)
        self.assertEqual([], result["notifications"])

    def test_claim_recovery_reuses_completed_agent_step(self):
        self.seed()
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        run = self.repo.get_or_create_run(event, NOW)
        self.repo.set_run(run["run_id"], "running", NOW)
        step_id = self.repo.begin_step(run["run_id"], "mock-agent", NOW)
        self.repo.finish_step(step_id, "demo-meaningful-v1", NOW)
        self.db.close()
        self.db = connect(self.path)
        self.repo = Repository(self.db)
        agent, adapter = MockAgentGateway(), RecordingAdapter()
        result = tick(self.repo, NOW, agent, adapter)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual([], agent.calls)
        self.assertEqual(1, len(adapter.calls))

    def test_unknown_agent_effect_blocks_replay(self):
        self.seed()
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        run = self.repo.get_or_create_run(event, NOW)
        self.repo.set_run(run["run_id"], "running", NOW)
        self.repo.begin_step(run["run_id"], "mock-agent", NOW)
        agent = MockAgentGateway()
        result = tick(self.repo, NOW, agent, RecordingAdapter())
        self.assertEqual("blocked", result["processed"][0]["outcome"])
        self.assertEqual([], agent.calls)
        self.assertEqual("unknown", self.repo.step(run["run_id"], "mock-agent")["status"])

    def test_unknown_notification_is_not_resent(self):
        self.seed()
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        run = self.repo.get_or_create_run(event, NOW)
        self.repo.set_run(run["run_id"], "running", NOW)
        step_id = self.repo.begin_step(run["run_id"], "mock-agent", NOW)
        self.repo.finish_step(step_id, "demo-meaningful-v1", NOW)
        notification = self.repo.create_notification(run, "Demo daily check: meaningful update", NOW)
        self.repo.mark_sending(notification["notification_id"], NOW)
        agent, adapter = MockAgentGateway(), RecordingAdapter()
        result = tick(self.repo, NOW, agent, adapter)
        self.assertEqual("blocked", result["processed"][0]["outcome"])
        self.assertEqual([], adapter.calls)
        self.assertEqual("unknown", result["notifications"][0]["status"])

    def test_event_deduplication_constraint(self):
        self.seed()
        Scheduler(self.repo).tick(NOW)
        event = self.db.execute("SELECT * FROM event_inbox").fetchone()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                """INSERT INTO event_inbox
                (event_id,event_type,source,schedule_id,deduplication_key,occurred_at,received_at,
                 data_classification,processing_status)
                VALUES ('duplicate','schedule.due','scheduler',?,?,?,?, 'internal','pending')""",
                (event["schedule_id"], event["deduplication_key"], event["occurred_at"], event["received_at"]),
            )


if __name__ == "__main__":
    unittest.main()






