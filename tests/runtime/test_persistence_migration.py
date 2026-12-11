import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from runtime.__main__ import tick
from runtime.core.agent_gateway import MockAgentGateway
from runtime.core.clock import utc_text
from runtime.core.contracts_v1 import DeliveryReceiptV1, VERSION
from runtime.database import connection
from runtime.database.connection import connect, init_db, require_schema
from runtime.database.repositories import Repository
from runtime.events.inbox import EventInbox
from runtime.scheduler.service import Scheduler


NOW = datetime(2026, 9, 23, 9, 0, tzinfo=timezone.utc)
TITLE = "Demo daily check: meaningful update"


class RecordingAdapter:
    def __init__(self):
        self.calls = []

    def send(self, delivery):
        self.calls.append(delivery.notification_id)
        return DeliveryReceiptV1(VERSION, delivery.notification_id, delivery.channel,
                                 "delivered", utc_text(NOW), "observed",
                                 "mock-receipt:" + delivery.notification_id)


class PersistenceMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"

    def tearDown(self):
        self.temp.cleanup()

    def old_database(self):
        db = connect(self.path)
        first = connection._files()[0]
        with patch.object(connection, "_files", return_value=[first]):
            init_db(db)
        repo = Repository(db)
        repo.seed_demo(NOW, NOW - timedelta(minutes=1), "Asia/Shanghai", "daily@09:00")
        Scheduler(repo).tick(NOW)
        event = EventInbox(repo).claim(NOW)
        run = repo.get_or_create_run(event, NOW)
        repo.set_run(run["run_id"], "running", NOW)
        agent_step = repo.begin_step(run["run_id"], "mock-agent", NOW)
        repo.finish_step(agent_step, "demo-meaningful-v1", NOW)
        notification_id = str(uuid4())
        db.execute(
            """INSERT INTO notification_deliveries
            (notification_id,run_id,automation_grant_id,channel,recipient_ref,priority,
             data_classification,title,deduplication_key,status,attempt_count,
             provider_receipt_ref,created_at,sent_at,updated_at)
            VALUES (?,?,?,'mock','local-demo','normal','internal',?,?,'delivered',1,?,?,?,?)""",
            (notification_id, run["run_id"], run["automation_grant_id"], TITLE,
             f"{run['run_id']}:mock", "mock-receipt:" + notification_id,
             utc_text(NOW), utc_text(NOW), utc_text(NOW)),
        )
        ids = run["run_id"], agent_step, notification_id
        db.close()
        return ids

    def test_old_database_upgrades_with_backup_and_validation(self):
        run_id, step_id, notification_id = self.old_database()
        db = connect(self.path)
        init_db(db)
        require_schema(db)
        backup = Path(str(self.path) + ".pre-0002_contract_execution.bak")
        self.assertTrue(backup.exists())
        self.assertTrue(Path(str(self.path) + ".pre-0003_notification_contract.bak").exists())
        self.assertTrue(Path(str(self.path) + ".pre-0004_credential_metadata.bak").exists())
        self.assertTrue(Path(str(self.path) + ".pre-0005_harness_state.bak").exists())
        self.assertTrue(Path(str(self.path) + ".pre-0006_conversation_gateway.bak").exists())
        self.assertTrue(Path(str(self.path) + ".pre-0007_wecom_delivery.bak").exists())
        with closing(sqlite3.connect(backup)) as old:
            self.assertEqual(1, old.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
            self.assertIsNone(old.execute(
                "SELECT name FROM sqlite_master WHERE name='agent_outcomes'").fetchone())
        self.assertEqual(len(connection._files()), db.execute(
            "SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
        self.assertEqual([], db.execute("PRAGMA foreign_key_check").fetchall())
        repo = Repository(db)
        self.assertEqual("demo-meaningful-v1", repo.step(run_id, "mock-agent")["output_ref"])
        self.assertEqual("legacy-mock-notification",
                         repo.load_notification_intent(notification_id).type)
        self.assertEqual("delivered", repo.load_delivery_receipt(notification_id).status)
        self.assertEqual(step_id, repo.step(run_id, "mock-agent")["step_id"])
        db.close()

    def test_validation_failure_rolls_back_current_migration(self):
        self.old_database()
        db = connect(self.path)
        with patch.object(connection, "_validate", side_effect=RuntimeError("injected validation failure")):
            with self.assertRaisesRegex(RuntimeError, "injected validation failure"):
                init_db(db)
        self.assertTrue(Path(str(self.path) + ".pre-0002_contract_execution.bak").exists())
        self.assertEqual(1, db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
        self.assertIsNone(db.execute(
            "SELECT name FROM sqlite_master WHERE name='agent_outcomes'").fetchone())
        self.assertEqual(1, db.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0])
        db.close()

    def test_notification_migration_validation_failure_keeps_prior_version(self):
        self.old_database()
        db = connect(self.path)
        validate = connection._validate

        def fail_notification(database, before, version):
            if version == "0003_notification_contract":
                raise RuntimeError("injected notification validation failure")
            return validate(database, before, version)

        with patch.object(connection, "_validate", side_effect=fail_notification):
            with self.assertRaisesRegex(RuntimeError, "injected notification validation failure"):
                init_db(db)
        self.assertEqual(2, db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
        self.assertIsNotNone(db.execute(
            "SELECT name FROM sqlite_master WHERE name='agent_outcomes'").fetchone())
        self.assertIsNone(db.execute(
            "SELECT name FROM sqlite_master WHERE name='notification_intents'").fetchone())
        self.assertEqual(1, db.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0])
        db.close()

    def test_new_contracts_persist_and_round_trip(self):
        db = connect(self.path)
        init_db(db)
        repo = Repository(db)
        repo.seed_demo(NOW, NOW - timedelta(minutes=1), "Asia/Shanghai", "daily@09:00")
        adapter = RecordingAdapter()
        result = tick(repo, NOW, MockAgentGateway(), adapter)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        run_id = result["processed"][0]["run_id"]
        step = repo.step(run_id, "mock-agent")
        self.assertEqual(f"outcome:{step['step_id']}", step["output_ref"])
        self.assertEqual(run_id, repo.load_agent_outcome(step).workflow_run_id)
        delivery = repo.one("notification_deliveries", "run_id", run_id)
        self.assertEqual(delivery["notification_id"], delivery["intent_id"])
        self.assertEqual(TITLE, repo.load_notification_intent(delivery["notification_id"]).title)
        self.assertEqual("observed", repo.load_delivery_receipt(
            delivery["notification_id"]).effect_certainty)
        self.assertEqual(1, len(adapter.calls))
        db.close()

    def test_historical_run_is_read_without_replay_or_duplicate(self):
        run_id, _, notification_id = self.old_database()
        db = connect(self.path)
        init_db(db)
        repo = Repository(db)
        agent, adapter = MockAgentGateway(), RecordingAdapter()
        result = tick(repo, NOW, agent, adapter)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual([], agent.calls)
        self.assertEqual([], adapter.calls)
        self.assertEqual(notification_id, repo.one(
            "notification_deliveries", "run_id", run_id)["notification_id"])
        self.assertEqual([], tick(repo, NOW, agent, adapter)["processed"])
        self.assertEqual(1, db.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0])
        db.close()

    def test_historical_unknown_delivery_stays_blocked(self):
        run_id, _, notification_id = self.old_database()
        old = connect(self.path)
        old.execute("""UPDATE notification_deliveries SET status='unknown',
                    provider_receipt_ref=NULL,sent_at=NULL WHERE notification_id=?""",
                    (notification_id,))
        old.close()
        db = connect(self.path)
        init_db(db)
        repo = Repository(db)
        agent, adapter = MockAgentGateway(), RecordingAdapter()
        result = tick(repo, NOW, agent, adapter)
        self.assertEqual("blocked", result["processed"][0]["outcome"])
        self.assertEqual([], agent.calls)
        self.assertEqual([], adapter.calls)
        self.assertEqual("unknown", repo.load_delivery_receipt(notification_id).status)
        self.assertEqual(1, db.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0])
        self.assertEqual(run_id, repo.one(
            "notification_deliveries", "run_id", run_id)["run_id"])
        db.close()


if __name__ == "__main__":
    unittest.main()


