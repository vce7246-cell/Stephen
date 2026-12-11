import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.__main__ import tick
from runtime.core.agent_gateway import MockAgentGateway
from runtime.core.clock import utc_text
from runtime.core.contracts import AgentResult
from runtime.core.contracts_v1 import (
    AgentInvocationV1, AgentOutcomeV1, DeliveryReceiptV1, NotificationProposalV1, VERSION,
)
from runtime.core.outcome_codec import encode_outcome
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.events.inbox import EventInbox
from runtime.scheduler.service import Scheduler


NOW = datetime(2026, 9, 23, 9, 0, tzinfo=timezone.utc)


def invocation() -> AgentInvocationV1:
    return AgentInvocationV1(
        contract_version=VERSION,
        invocation_id="invoke-1",
        workflow_run_id="run-1",
        workflow_id="demo-daily-check",
        workflow_version="1",
        trigger={"event_id": "event-1", "event_type": "schedule.due",
                 "occurred_at": NOW.isoformat(), "summary": "daily demo", "input_refs": []},
        goal="Run approved local demo",
        expected_result_schema="agent-outcome/1.0",
        memory_query_policy={"categories": [], "purpose": "mock-only"},
        allowed_capabilities=["mock.agent"],
        authorization_context={"user_ref": "local-demo", "grant_id": "demo-mock-grant",
                               "grant_capabilities": ["mock.agent"],
                               "workflow_capabilities": ["mock.agent"]},
        notification_context={"channel_candidates": ["mock"], "content_limit": 120},
        correlation_id="event-1",
    )


def custom_outcome(request: AgentInvocationV1, *, wrong_identity=False) -> AgentOutcomeV1:
    return AgentOutcomeV1(
        contract_version=VERSION,
        invocation_id="wrong" if wrong_identity else request.invocation_id,
        workflow_run_id=request.workflow_run_id,
        status="completed",
        meaningful=True,
        result_ref="custom:result-1",
        summary="Custom gateway update",
        selected_skills=[],
        tool_call_refs=[],
        observed_effects=[],
        provenance_refs=[],
        proposed_notification=NotificationProposalV1(
            contract_version=VERSION,
            source_workflow_run_id=request.workflow_run_id,
            type="demo-update",
            suggested_priority="normal",
            source_refs=[],
            meaningful_reason="custom test update",
            safe_summary="Custom gateway update",
        ),
    )


class SpyGateway:
    def __init__(self, wrong_identity=False, legacy_result=False):
        self.requests = []
        self.calls = []
        self.wrong_identity = wrong_identity
        self.legacy_result = legacy_result

    def invoke(self, request):
        self.requests.append(request)
        self.calls.append(request.invocation_id)
        if self.legacy_result:
            return AgentResult("demo-meaningful-v1", True, "Legacy result")
        return custom_outcome(request, wrong_identity=self.wrong_identity)


class RecordingAdapter:
    def __init__(self):
        self.titles = []

    def send(self, delivery):
        self.titles.append(delivery.safe_title)
        return DeliveryReceiptV1(VERSION, delivery.notification_id, delivery.channel,
                                 "delivered", utc_text(NOW), "observed",
                                 "mock-receipt:" + delivery.notification_id)


class GatewayMigrationTests(unittest.TestCase):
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

    def test_mock_gateway_contract_and_demo_behavior(self):
        gateway = MockAgentGateway()
        outcome = gateway.invoke(invocation())
        self.assertIsInstance(outcome, AgentOutcomeV1)
        self.assertEqual("completed", outcome.status)
        self.assertTrue(outcome.meaningful)
        self.assertEqual("Demo daily check: meaningful update", outcome.proposed_notification.safe_summary)
        self.assertEqual(["invoke-1"], gateway.calls)
        self.assertFalse(MockAgentGateway(meaningful=False).invoke(invocation()).meaningful)

    def test_runner_uses_gateway_outcome_not_fixture_decoder(self):
        gateway, adapter = SpyGateway(), RecordingAdapter()
        result = tick(self.repo, NOW, gateway, adapter)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertIsInstance(gateway.requests[0], AgentInvocationV1)
        self.assertEqual(["mock.agent"], gateway.requests[0].allowed_capabilities)
        self.assertEqual(["Custom gateway update"], adapter.titles)
        run_id = result["processed"][0]["run_id"]
        self.assertEqual("custom:result-1", self.repo.one("workflow_runs", "run_id", run_id)["result_ref"])
        step = self.repo.step(run_id, "mock-agent")
        self.assertEqual(f"outcome:{step['step_id']}", step["output_ref"])

    def _assert_bad_gateway_blocked(self, gateway):
        adapter = RecordingAdapter()
        result = tick(self.repo, NOW, gateway, adapter)
        self.assertEqual("blocked", result["processed"][0]["outcome"])
        self.assertEqual([], adapter.titles)
        self.assertEqual("unknown", self.repo.step(result["processed"][0]["run_id"], "mock-agent")["status"])

    def test_mismatched_gateway_identity_is_blocked(self):
        self._assert_bad_gateway_blocked(SpyGateway(wrong_identity=True))

    def test_legacy_gateway_result_is_blocked(self):
        self._assert_bad_gateway_blocked(SpyGateway(legacy_result=True))

    def test_invalid_gateway_outcome_is_blocked(self):
        class InvalidGateway(SpyGateway):
            def invoke(self, request):
                outcome = super().invoke(request)
                object.__setattr__(outcome, "status", "unregistered-status")
                return outcome

        self._assert_bad_gateway_blocked(InvalidGateway())

    def test_new_checkpoint_recovery_does_not_reinvoke_gateway(self):
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        run = self.repo.get_or_create_run(event, NOW)
        self.repo.set_run(run["run_id"], "running", NOW)
        step_id = self.repo.begin_step(run["run_id"], "mock-agent", NOW)
        request = replace(invocation(), invocation_id=step_id, workflow_run_id=run["run_id"])
        self.repo.finish_step(step_id, encode_outcome(custom_outcome(request)), NOW)
        self.db.close()
        self.db = connect(self.path)
        self.repo = Repository(self.db)
        gateway, adapter = SpyGateway(), RecordingAdapter()
        result = tick(self.repo, NOW, gateway, adapter)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual([], gateway.calls)
        self.assertEqual(["Custom gateway update"], adapter.titles)

    def test_legacy_checkpoint_is_not_rewritten_or_replayed(self):
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        run = self.repo.get_or_create_run(event, NOW)
        self.repo.set_run(run["run_id"], "running", NOW)
        step_id = self.repo.begin_step(run["run_id"], "mock-agent", NOW)
        self.repo.finish_step(step_id, "demo-meaningful-v1", NOW)
        gateway, adapter = SpyGateway(), RecordingAdapter()
        result = tick(self.repo, NOW, gateway, adapter)
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual([], gateway.calls)
        self.assertEqual("demo-meaningful-v1", self.repo.step(run["run_id"], "mock-agent")["output_ref"])
        self.assertEqual(["Demo daily check: meaningful update"], adapter.titles)

    def test_missing_legacy_checkpoint_blocks_without_replay(self):
        Scheduler(self.repo).tick(NOW)
        event = EventInbox(self.repo).claim(NOW)
        run = self.repo.get_or_create_run(event, NOW)
        self.repo.set_run(run["run_id"], "running", NOW)
        step_id = self.repo.begin_step(run["run_id"], "mock-agent", NOW)
        self.repo.finish_step(step_id, "demo-meaningful-v1", NOW)
        self.db.execute("UPDATE workflow_steps SET output_ref=NULL WHERE step_id=?", (step_id,))
        gateway, adapter = SpyGateway(), RecordingAdapter()
        result = tick(self.repo, NOW, gateway, adapter)
        self.assertEqual("blocked", result["processed"][0]["outcome"])
        self.assertEqual([], gateway.calls)
        self.assertEqual([], adapter.titles)


if __name__ == "__main__":
    unittest.main()
