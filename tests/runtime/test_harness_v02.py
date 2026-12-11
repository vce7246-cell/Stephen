"""Durable Harness planning, recovery and unified entry-point checks."""

import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.__main__ import tick
from runtime.core.contracts_v1 import AgentInvocationV1, VERSION
from runtime.database import connection
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.harness import (HarnessGateway, HarnessStore, LLMPlanner,
                             PlanCandidate, PlanValidationError)
from tests.runtime.test_harness_mvp import HarnessTests, SequencePlanner


class Model:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.inputs = []

    def complete_plan(self, data):
        self.inputs.append(data)
        return self.responses.pop(0)


class HarnessV02Tests(HarnessTests):
    def test_structured_model_plan_cannot_supply_tool_arguments(self):
        model = Model(json.dumps({"user_intent": "read mail", "goal": "summarize mail",
                                  "candidate_capability": "gmail.read", "query": "raw:secret"}))
        harness = self.harness(LLMPlanner(model), store=HarnessStore(self.db))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "查看今天邮件")
        result = harness.continue_task(session, "user", task)
        self.assertEqual("blocked", result.state)
        self.assertEqual("invalid_plan", harness.trace(session, "user", task)[-1].reason_code)
        self.assertEqual([], self.mail.calls)
        self.assertEqual(["gmail.read", "ai_research.search"],
                         [item["tool_id"] for item in model.inputs[0]["capability_context"]])

    def test_unknown_registered_capability_is_rejected_by_harness(self):
        harness = self.harness(LLMPlanner(Model(
            '{"user_intent":"calendar","goal":"write","candidate_capability":"calendar.write"}')),
            store=HarnessStore(self.db))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "查看今天邮件")
        self.assertEqual("blocked", harness.continue_task(session, "user", task).state)
        self.assertEqual([], self.mail.calls)

    def test_restart_resumes_completed_tool_without_replay(self):
        class Interrupted(SequencePlanner):
            def propose(self, context):
                if self.contexts:
                    raise KeyboardInterrupt("process interrupted after tool checkpoint")
                return super().propose(context)

        harness = self.harness(Interrupted(PlanCandidate("tool", "gmail", "gmail.read")),
                               store=HarnessStore(self.db))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "查看今天邮件")
        with self.assertRaises(KeyboardInterrupt):
            harness.continue_task(session, "user", task)
        self.assertEqual(["list", "get"], self.mail.calls)
        recovered = self.harness(SequencePlanner(PlanCandidate("finish")),
                                 store=HarnessStore(self.db))
        result = HarnessGateway(recovered).resume(session, "user", task)
        self.assertEqual("completed", result.state)
        self.assertIn("PRIVATE_SUBJECT", result.text)
        self.assertEqual(["list", "get"], self.mail.calls)
        trace = recovered.trace(session, "user", task)
        self.assertEqual(list(range(1, len(trace) + 1)), [e.sequence for e in trace])
        self.assertNotIn("PRIVATE_SUBJECT", str(trace))

    def test_started_tool_without_result_is_not_replayed(self):
        harness = self.harness(SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read")),
                               store=HarnessStore(self.db))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "查看今天邮件")
        original = harness._bindings["gmail.read"][1].ask
        def interrupt(_):
            raise KeyboardInterrupt("interrupted while provider might execute")
        harness._bindings["gmail.read"][1].ask = interrupt
        try:
            with self.assertRaises(KeyboardInterrupt):
                harness.continue_task(session, "user", task)
        finally:
            harness._bindings["gmail.read"][1].ask = original
        recovered = self.harness(SequencePlanner(), store=HarnessStore(self.db))
        result = recovered.continue_task(session, "user", task)
        self.assertEqual("blocked", result.state)
        self.assertEqual([], self.mail.calls)
        self.assertEqual("unknown_effect", recovered.trace(session, "user", task)[-1].reason_code)

    def _invocation(self, *, allowed=None):
        capabilities = allowed or ["ai-research-search", "ai-research-read"]
        return AgentInvocationV1(
            VERSION, "invocation-1", "run-1", "daily-ai-research-briefing", "1",
            {"event_id": "event-1", "event_type": "schedule.due",
             "occurred_at": datetime(2026, 9, 24, tzinfo=timezone.utc).isoformat(),
             "summary": "schedule.due:schedule-1:2026-09-24", "input_refs": []},
            "Reviewed daily AI research", "agent-outcome/1.0",
            {"categories": [], "purpose": "none"}, capabilities,
            {"user_ref": "user", "grant_id": "grant", "grant_capabilities": capabilities,
             "workflow_capabilities": capabilities},
            {"channel_candidates": ["mock"], "content_limit": 120}, "event-1")

    def test_interactive_and_scheduled_share_harness_and_invocation_is_idempotent(self):
        model = Model('{"user_intent":"research","goal":"summarize","candidate_capability":"ai_research.search"}',
                      '{"user_intent":"research","goal":"summarize","candidate_capability":"finish"}',
                      '{"user_intent":"mail","goal":"summarize","candidate_capability":"gmail.read"}',
                      '{"user_intent":"mail","goal":"summarize","candidate_capability":"finish"}')
        harness = self.harness(LLMPlanner(model), store=HarnessStore(self.db))
        gateway = HarnessGateway(harness)
        request = self._invocation()
        scheduled = gateway.invoke(request)
        self.assertEqual("completed", scheduled.status)
        self.assertTrue(scheduled.proposed_notification)
        calls = len(self.public.calls)
        restarted = HarnessGateway(self.harness(LLMPlanner(Model()), store=HarnessStore(self.db)))
        self.assertEqual(scheduled.to_json(), restarted.invoke(request).to_json())
        self.assertEqual(calls, len(self.public.calls))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        with self.assertRaisesRegex(ValueError, "grant is not active"):
            restarted.invoke(request)
        self.db.execute("UPDATE automation_grants SET status='active' WHERE grant_id='grant'")
        session = gateway.create_session("user")
        interactive = gateway.interactive(session, "user", "查看今天邮件")
        self.assertEqual("completed", interactive.state)
        self.assertIn("PRIVATE_SUBJECT", interactive.text)

    def test_workflow_ceiling_rejects_before_tool_execution(self):
        harness = self.harness(SequencePlanner(PlanCandidate("tool", "gmail", "gmail.read")),
                               store=HarnessStore(self.db))
        gateway = HarnessGateway(harness)
        with self.assertRaises(ValueError):
            gateway.invoke(self._invocation(allowed=["gmail-read"]))
        self.assertFalse(self.public.calls)
        self.assertFalse(self.mail.calls)

    def test_scheduler_workflow_uses_same_gateway_and_persists_trace(self):
        stamp = datetime(2026, 9, 24, 4, tzinfo=timezone.utc)
        self.db.execute(
            """INSERT INTO schedules
               (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,
                timezone,enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
               VALUES ('research-schedule','daily-ai-research-briefing','1','grant',
                       'daily@08:00','Asia/Shanghai',1,?,'run-once','forbid-overlap',?,?)""",
            ((stamp - timedelta(minutes=1)).isoformat(), stamp.isoformat(), stamp.isoformat()))
        planner = LLMPlanner(Model(
            '{"user_intent":"research","goal":"summarize","candidate_capability":"ai_research.search"}',
            '{"user_intent":"research","goal":"summarize","candidate_capability":"finish"}'))
        gateway = HarnessGateway(self.harness(planner, store=HarnessStore(self.db)))
        outcome = tick(Repository(self.db), stamp, agent=gateway)
        self.assertEqual("succeeded", outcome["processed"][0]["outcome"])
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM harness_tasks").fetchone()[0])
        self.assertEqual(1, self.db.execute(
            "SELECT COUNT(*) FROM harness_trace_events WHERE event_type='task.finished'").fetchone()[0])

    def test_v4_upgrade_failure_rolls_back_only_new_harness_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prior.sqlite3"
            db = connect(path)
            try:
                with patch.object(connection, "_files", return_value=connection._files()[:4]):
                    init_db(db)
                original = connection._validate
                def fail_v5(database, before, version):
                    if version == "0005_harness_state":
                        raise RuntimeError("injected harness validation failure")
                    return original(database, before, version)
                with patch.object(connection, "_validate", side_effect=fail_v5):
                    with self.assertRaisesRegex(RuntimeError, "injected harness"):
                        init_db(db)
                self.assertEqual(4, db.execute(
                    "SELECT COUNT(*) FROM schema_migrations").fetchone()[0])
                self.assertIsNone(db.execute(
                    "SELECT name FROM sqlite_master WHERE name='harness_tasks'").fetchone())
                self.assertTrue(Path(str(path) + ".pre-0005_harness_state.bak").exists())
            finally:
                db.close()


if __name__ == "__main__":
    import unittest
    unittest.main()
