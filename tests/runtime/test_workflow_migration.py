import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.__main__ import tick
from runtime.core.agent_gateway import MockAgentGateway
from runtime.core.clock import utc_text
from runtime.core.contracts_v1 import DeliveryReceiptV1, VERSION, WorkflowDefinitionV1
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.events.inbox import EventInbox
from runtime.notifications.channels import mock_channel_registry
from runtime.notifications.service import NotificationService
from runtime.scheduler.service import Scheduler
from runtime.workflows.definitions import DEFAULT_REGISTRY, DEMO_WORKFLOW, WorkflowRegistry
from runtime.workflows.runner import WorkflowRunner


NOW = datetime(2026, 9, 23, 9, 0, tzinfo=timezone.utc)
TITLE = "Demo daily check: meaningful update"


class RecordingAdapter:
    def __init__(self, order=None, *, fail=False):
        self.calls = []
        self.order = order
        self.fail = fail

    def send(self, delivery):
        self.calls.append(delivery.notification_id)
        if self.order is not None:
            self.order.append("notification")
        if self.fail:
            raise RuntimeError("mock delivery result unknown")
        return DeliveryReceiptV1(VERSION, delivery.notification_id, delivery.channel,
                                 "delivered", utc_text(NOW), "observed",
                                 "mock-receipt:" + delivery.notification_id)


class OrderedGateway(MockAgentGateway):
    def __init__(self, order, fail_on_call=None):
        super().__init__()
        self.order = order
        self.fail_on_call = fail_on_call

    def invoke(self, request):
        self.order.append("agent")
        if len(self.order) == self.fail_on_call:
            self.calls.append(request.invocation_id)
            raise RuntimeError("mock agent result unknown")
        return super().invoke(request)


def two_agent_registry():
    payload = DEMO_WORKFLOW.to_dict()
    payload["steps"].insert(1, {
        "step_key": "second-agent", "kind": "agent", "depends_on": ["mock-agent"],
        "input_refs": [], "output_schema": "agent-outcome/1.0",
        "idempotency_key_template": "{run_id}:second-agent", "retry_class": "non_retryable",
    })
    payload["steps"][2]["depends_on"] = ["second-agent"]
    return WorkflowRegistry((WorkflowDefinitionV1.from_dict(payload),),
                            {"demo-goal/1": "Run the approved local demo daily check"})


class WorkflowMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.db = connect(self.path)
        init_db(self.db)
        self.repo = Repository(self.db)
        self.repo.seed_demo(NOW, NOW - timedelta(minutes=1), "Asia/Shanghai", "daily@09:00")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_definition_loading_is_versioned_and_defensive(self):
        loaded = DEFAULT_REGISTRY.load("demo-daily-check", "1", "schedule.due", "scheduler")
        self.assertEqual(["mock-agent", "mock-notification"],
                         [step["step_key"] for step in loaded.steps])
        loaded.steps[0]["kind"] = "notification"
        self.assertEqual("agent", DEFAULT_REGISTRY.load(
            "demo-daily-check", "1", "schedule.due", "scheduler").steps[0]["kind"])
        for workflow_id, version, event_type, source in (
            ("demo-daily-check", "2", "schedule.due", "scheduler"),
            ("demo-daily-check", "1", "gmail.snapshot.ready", "gmail"),
            ("unknown", "1", "schedule.due", "scheduler"),
        ):
            with self.assertRaises(ValueError):
                DEFAULT_REGISTRY.load(workflow_id, version, event_type, source)

    def test_registered_step_order_controls_execution(self):
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        order = []
        gateway, adapter = OrderedGateway(order), RecordingAdapter(order)
        runner = WorkflowRunner(self.repo, gateway,
                                NotificationService(self.repo, mock_channel_registry(adapter)),
                                registry=two_agent_registry())
        self.assertEqual("succeeded", runner.run(event, NOW))
        self.assertEqual(["agent", "agent", "notification"], order)
        run = self.db.execute("SELECT * FROM workflow_runs").fetchone()
        steps = self.db.execute("SELECT step_key,status FROM workflow_steps WHERE run_id=?", (run["run_id"],)).fetchall()
        self.assertEqual({"mock-agent": "succeeded", "second-agent": "succeeded",
                          "mock-notification": "succeeded"},
                         {step["step_key"]: step["status"] for step in steps})

    def test_second_step_failure_blocks_dependents_and_replay(self):
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        order = []
        gateway, adapter = OrderedGateway(order, fail_on_call=2), RecordingAdapter(order)
        runner = WorkflowRunner(self.repo, gateway,
                                NotificationService(self.repo, mock_channel_registry(adapter)),
                                registry=two_agent_registry())
        self.assertEqual("blocked", runner.run(event, NOW))
        run = self.db.execute("SELECT * FROM workflow_runs").fetchone()
        self.assertEqual("succeeded", self.repo.step(run["run_id"], "mock-agent")["status"])
        self.assertEqual("unknown", self.repo.step(run["run_id"], "second-agent")["status"])
        self.assertIsNone(self.repo.step(run["run_id"], "mock-notification"))
        self.assertEqual([], adapter.calls)
        self.assertEqual("blocked", runner.run(event, NOW))
        self.assertEqual(2, len(gateway.calls))

    def test_repeat_execution_preserves_step_and_delivery_ids(self):
        gateway, adapter = MockAgentGateway(), RecordingAdapter()
        first = tick(self.repo, NOW, gateway, adapter)
        run_id = first["processed"][0]["run_id"]
        first_steps = {row["step_key"]: row["step_id"] for row in self.db.execute(
            "SELECT step_key,step_id FROM workflow_steps WHERE run_id=?", (run_id,))}
        first_delivery = first["notifications"][0]["notification_id"]
        self.assertEqual({"mock-agent", "mock-notification"}, set(first_steps))
        self.assertEqual([], tick(self.repo, NOW, gateway, adapter)["processed"])
        self.assertEqual(first_steps, {row["step_key"]: row["step_id"] for row in self.db.execute(
            "SELECT step_key,step_id FROM workflow_steps WHERE run_id=?", (run_id,))})
        self.assertEqual(first_delivery, self.repo.one("notification_deliveries", "run_id", run_id)["notification_id"])
        self.assertEqual(1, len(gateway.calls))
        self.assertEqual(1, len(adapter.calls))

    def test_legacy_agent_checkpoint_recovers_without_replay(self):
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        run = self.repo.get_or_create_run(event, NOW)
        self.repo.set_run(run["run_id"], "running", NOW)
        step_id = self.repo.begin_step(run["run_id"], "mock-agent", NOW)
        self.repo.finish_step(step_id, "demo-meaningful-v1", NOW)
        gateway, adapter = MockAgentGateway(), RecordingAdapter()
        result = tick(self.repo, NOW, gateway, adapter)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual([], gateway.calls)
        self.assertEqual("demo-meaningful-v1", self.repo.step(run["run_id"], "mock-agent")["output_ref"])
        self.assertEqual("succeeded", self.repo.step(run["run_id"], "mock-notification")["status"])

    def test_delivered_notification_reconciles_interrupted_step(self):
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        run = self.repo.get_or_create_run(event, NOW)
        self.repo.set_run(run["run_id"], "running", NOW)
        agent_step = self.repo.begin_step(run["run_id"], "mock-agent", NOW)
        self.repo.finish_step(agent_step, "demo-meaningful-v1", NOW)
        notice_step = self.repo.begin_step(run["run_id"], "mock-notification", NOW)
        notice = self.repo.create_notification(run, TITLE, NOW)
        self.repo.mark_sending(notice["notification_id"], NOW)
        self.repo.mark_delivered(notice["notification_id"], "mock-receipt", NOW)
        self.db.close()
        self.db = connect(self.path)
        self.repo = Repository(self.db)
        gateway, adapter = MockAgentGateway(), RecordingAdapter()
        result = tick(self.repo, NOW, gateway, adapter)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual([], gateway.calls)
        self.assertEqual([], adapter.calls)
        self.assertEqual("succeeded", self.repo.step(run["run_id"], "mock-notification")["status"])
        self.assertEqual(notice["notification_id"], self.repo.step(run["run_id"], "mock-notification")["output_ref"])
        self.assertEqual(notice_step, self.repo.step(run["run_id"], "mock-notification")["step_id"])

    def test_notification_failure_is_unknown_and_not_resent(self):
        gateway, adapter = MockAgentGateway(), RecordingAdapter(fail=True)
        result = tick(self.repo, NOW, gateway, adapter)
        self.assertEqual("blocked", result["processed"][0]["outcome"])
        run_id = result["processed"][0]["run_id"]
        self.assertEqual("unknown", self.repo.step(run_id, "mock-notification")["status"])
        self.assertEqual("unknown", self.repo.one("notification_deliveries", "run_id", run_id)["status"])
        tick(self.repo, NOW, gateway, adapter)
        self.assertEqual(1, len(adapter.calls))


if __name__ == "__main__":
    unittest.main()
