import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.conversation.wecom_api import WeComDeliveryError
from runtime.core.agent_gateway import MockAgentGateway
from runtime.core.clock import utc_text
from runtime.core.contracts_v1 import (
    ApprovedDeliveryV1, DeliveryReceiptV1, NotificationIntentV1, VERSION,
)
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.events.inbox import EventInbox
from runtime.notifications.channels import mock_channel_registry
from runtime.notifications.service import NotificationService
from runtime.scheduler.service import Scheduler
from runtime.workflows.runner import WorkflowRunner


NOW = datetime(2026, 9, 23, 9, 0, tzinfo=timezone.utc)
TITLE = "Demo daily check: meaningful update"


class RecordingAdapter:
    def __init__(self, *, fail=False, mismatch=False):
        self.calls = []
        self.fail = fail
        self.mismatch = mismatch

    def send(self, delivery):
        self.calls.append(delivery)
        if self.fail:
            raise RuntimeError("delivery effect unknown")
        return DeliveryReceiptV1(
            VERSION, "wrong-id" if self.mismatch else delivery.notification_id,
            delivery.channel, "delivered", utc_text(NOW), "observed",
            "mock-receipt:" + delivery.notification_id,
        )


class RecordingGateway:
    def __init__(self, service):
        self.service = service
        self.intents = []

    def deliver(self, intent, now):
        self.intents.append(intent)
        return self.service.deliver(intent, now)


class NotificationMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.sqlite3")
        init_db(self.db)
        self.repo = Repository(self.db)
        self.repo.seed_demo(NOW, NOW - timedelta(minutes=1), "Asia/Shanghai", "daily@09:00")
        Scheduler(self.repo).tick(NOW)
        self.event = EventInbox(self.repo).claim(NOW)
        self.run = self.repo.get_or_create_run(self.event, NOW)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def intent(self):
        return NotificationIntentV1(
            contract_version=VERSION, notification_id="notice-1",
            source_workflow_run_id=self.run["run_id"], automation_grant_id="demo-mock-grant",
            user_ref="local-demo", type="demo-update", priority="normal", title=TITLE,
            action_refs=[], data_classification="internal", preferred_channels=["mock"],
            deduplication_key=f"{self.run['run_id']}:mock", requires_acknowledgement=False,
        )

    def test_runner_creates_intent_and_adapter_receives_approved_delivery(self):
        adapter = RecordingAdapter()
        gateway = RecordingGateway(NotificationService(self.repo, mock_channel_registry(adapter)))
        runner = WorkflowRunner(self.repo, MockAgentGateway(), gateway)
        self.assertEqual("succeeded", runner.run(self.event, NOW))
        self.assertEqual(1, len(gateway.intents))
        intent = gateway.intents[0]
        self.assertIsInstance(intent, NotificationIntentV1)
        self.assertEqual(self.run["run_id"], intent.source_workflow_run_id)
        self.assertEqual(["mock"], intent.preferred_channels)
        self.assertEqual(TITLE, intent.title)
        self.assertEqual(1, len(adapter.calls))
        self.assertIsInstance(adapter.calls[0], ApprovedDeliveryV1)
        self.assertEqual(intent.notification_id, adapter.calls[0].notification_id)

    def test_receipt_is_persisted_and_returned(self):
        adapter = RecordingAdapter()
        receipt = NotificationService(self.repo, mock_channel_registry(adapter)).deliver(self.intent(), NOW)
        row = self.repo.one("notification_deliveries", "run_id", self.run["run_id"])
        self.assertIsInstance(receipt, DeliveryReceiptV1)
        self.assertEqual("delivered", receipt.status)
        self.assertEqual("observed", receipt.effect_certainty)
        self.assertEqual(receipt.provider_receipt_ref, row["provider_receipt_ref"])
        self.assertEqual("delivered", row["status"])

    def test_duplicate_intent_returns_receipt_without_resending(self):
        adapter = RecordingAdapter()
        service = NotificationService(self.repo, mock_channel_registry(adapter))
        first = service.deliver(self.intent(), NOW)
        second = service.deliver(self.intent(), NOW)
        self.assertEqual(first.provider_receipt_ref, second.provider_receipt_ref)
        self.assertEqual(1, len(adapter.calls))
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0])

    def test_losing_delivery_claim_never_sends_twice(self):
        adapter = RecordingAdapter()
        service = NotificationService(self.repo, mock_channel_registry(adapter))
        competing_db = connect(Path(self.temp.name) / "state.sqlite3")
        competing_repo = Repository(competing_db)
        original_claim = self.repo.mark_sending

        def competing_claim(notification_id, now):
            competing_repo.mark_sending(notification_id, now)
            return original_claim(notification_id, now)

        try:
            with patch.object(self.repo, "mark_sending", side_effect=competing_claim):
                receipt = service.deliver(self.intent(), NOW)
        finally:
            competing_db.close()
        self.assertEqual("unknown", receipt.status)
        self.assertEqual([], adapter.calls)
        self.assertEqual("sending", self.repo.one(
            "notification_deliveries", "run_id", self.run["run_id"])["status"])

    def test_grant_revoked_after_claim_never_sends(self):
        adapter = RecordingAdapter()
        service = NotificationService(self.repo, mock_channel_registry(adapter))
        competing_db = connect(Path(self.temp.name) / "state.sqlite3")
        original_claim = self.repo.mark_sending

        def revoke_after_claim(notification_id, now):
            claimed = original_claim(notification_id, now)
            competing_db.execute(
                "UPDATE automation_grants SET status='revoked' WHERE grant_id='demo-mock-grant'")
            return claimed

        try:
            with patch.object(self.repo, "mark_sending", side_effect=revoke_after_claim):
                receipt = service.deliver(self.intent(), NOW)
        finally:
            competing_db.close()
        self.assertEqual("failed", receipt.status)
        self.assertEqual([], adapter.calls)

    def test_duplicate_run_with_new_id_does_not_create_orphan_intent(self):
        adapter = RecordingAdapter()
        service = NotificationService(self.repo, mock_channel_registry(adapter))
        service.deliver(self.intent(), NOW)
        changed = replace(self.intent(), notification_id="notice-2")
        self.assertEqual("failed", service.deliver(changed, NOW).status)
        self.assertEqual(1, len(adapter.calls))
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM notification_intents").fetchone()[0])

    def test_unknown_effect_blocks_replay(self):
        adapter = RecordingAdapter(fail=True)
        service = NotificationService(self.repo, mock_channel_registry(adapter))
        self.assertEqual("unknown", service.deliver(self.intent(), NOW).status)
        self.assertEqual("unknown", service.deliver(self.intent(), NOW).status)
        self.assertEqual(1, len(adapter.calls))
        self.assertEqual("unknown", self.repo.one(
            "notification_deliveries", "run_id", self.run["run_id"])["status"])

    def test_sender_diagnostic_is_sanitized_and_unknown_does_not_retry(self):
        class RejectedAdapter:
            calls = 0

            def send(self, delivery):
                self.calls += 1
                raise WeComDeliveryError(
                    "private token and response", stage="send", category="rejected",
                    code=60020, http_status=200,
                    request_at=datetime(2026, 9, 23, 9, 0, tzinfo=timezone.utc))

        adapter = RejectedAdapter()
        service = NotificationService(self.repo, mock_channel_registry(adapter))
        with self.assertLogs("runtime.notifications.sender", level="ERROR") as captured:
            self.assertEqual("unknown", service.deliver(self.intent(), NOW).status)
        line = captured.output[0]
        for expected in ("notification_id=notice-1", f"run_id={self.run['run_id']}",
                         "stage=send", "category=rejected", "http_status=200",
                         "errcode=60020", "request_at=2026-09-23T09:00:00.000+00:00"):
            self.assertIn(expected, line)
        self.assertNotIn("private", line)
        self.assertEqual("unknown", service.deliver(self.intent(), NOW).status)
        self.assertEqual(1, adapter.calls)

    def test_unexpected_sender_exception_logs_type_not_message(self):
        adapter = RecordingAdapter(fail=True)
        service = NotificationService(self.repo, mock_channel_registry(adapter))
        with self.assertLogs("runtime.notifications.sender", level="ERROR") as captured:
            self.assertEqual("unknown", service.deliver(self.intent(), NOW).status)
        self.assertIn("category=RuntimeError", captured.output[0])
        self.assertIn("request_at=unavailable", captured.output[0])
        self.assertNotIn("delivery effect unknown", captured.output[0])

    def test_mismatched_receipt_is_unknown(self):
        adapter = RecordingAdapter(mismatch=True)
        with self.assertLogs("runtime.notifications.sender", level="ERROR") as captured:
            receipt = NotificationService(self.repo, mock_channel_registry(adapter)).deliver(self.intent(), NOW)
        self.assertEqual("unknown", receipt.status)
        self.assertEqual("unknown", receipt.effect_certainty)
        self.assertIn("stage=receipt", captured.output[0])
        self.assertIn("category=ValueError", captured.output[0])
        self.assertNotIn("unconfirmed delivery", captured.output[0])
        self.assertEqual("unknown", self.repo.one(
            "notification_deliveries", "run_id", self.run["run_id"])["status"])

    def test_revoked_grant_prevents_delivery(self):
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='demo-mock-grant'")
        adapter = RecordingAdapter()
        receipt = NotificationService(self.repo, mock_channel_registry(adapter)).deliver(self.intent(), NOW)
        self.assertEqual("failed", receipt.status)
        self.assertEqual("no_effect", receipt.effect_certainty)
        self.assertEqual([], adapter.calls)
        self.assertIsNone(self.repo.one("notification_deliveries", "run_id", self.run["run_id"]))


if __name__ == "__main__":
    unittest.main()
