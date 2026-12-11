"""Conversation identity, normalization and idempotency over the frozen Harness."""

import unittest
from datetime import datetime, timezone

from runtime.conversation import (ConversationGateway, ConversationStore,
                                  LocalMockAdapter)
from runtime.harness import HarnessGateway, HarnessStore, PlanCandidate
from tests.runtime import test_harness_mvp as harness_fixtures


class ConversationGatewayTests(unittest.TestCase):
    def setUp(self):
        self.fixture = harness_fixtures.HarnessTests("test_research_loop_context_trace_and_adapter")
        self.fixture.setUp()
        self.store = ConversationStore(self.fixture.db)

    def tearDown(self):
        self.fixture.tearDown()

    @staticmethod
    def message(message_id="m1", sender="alice", conversation="thread-1",
                text="今天AI领域有什么更新"):
        return {"message_id": message_id, "sender_ref": sender,
                "conversation_ref": conversation, "text": text,
                "received_at": datetime.now(timezone.utc).isoformat()}

    def gateway(self, planner, adapters=None):
        harness = self.fixture.harness(planner, store=HarnessStore(self.fixture.db))
        agent = HarnessGateway(harness)
        adapters = adapters or (LocalMockAdapter({"alice": "user", "bob": "user"}),)
        return ConversationGateway(agent, self.store, adapters), harness

    def test_new_conversation_success_and_safe_trace_reference(self):
        gateway, harness = self.gateway(harness_fixtures.SequencePlanner(
            PlanCandidate("tool", "ai_research", "ai_research.search"),
            PlanCandidate("finish")))
        response = gateway.receive("local", self.message())
        self.assertEqual("completed", response.status)
        self.assertIn("不足以可靠判断哪些值得学习", response.text)
        self.assertEqual(f"harness-trace:{response.task_ref}", response.trace_ref)
        self.assertNotIn("PRIVATE_SUBJECT", str(response))
        row = self.fixture.db.execute("SELECT * FROM conversation_sessions").fetchone()
        self.assertEqual("user", row["user_ref"])
        self.assertEqual("local", row["channel"])
        self.assertEqual("task.finished", harness.trace(
            row["harness_session_ref"], "user", response.task_ref)[-1].event_type)
        self.assertEqual(2, len(self.fixture.public.calls))

    def test_existing_conversation_continues_same_harness_session_after_restart(self):
        first, _ = self.gateway(harness_fixtures.SequencePlanner(
            PlanCandidate("tool", "ai_research", "ai_research.search"),
            PlanCandidate("finish")))
        self.assertEqual("completed", first.receive("local", self.message()).status)
        session_id = self.fixture.db.execute(
            "SELECT harness_session_ref FROM conversation_sessions").fetchone()[0]
        second, _ = self.gateway(harness_fixtures.SequencePlanner(
            PlanCandidate("tool", "ai_research", "ai_research.search"),
            PlanCandidate("finish")))
        reply = second.receive("local", self.message("m2"))
        self.assertEqual("completed", reply.status)
        self.assertEqual(session_id, self.fixture.db.execute(
            "SELECT harness_session_ref FROM conversation_sessions").fetchone()[0])
        self.assertEqual(1, self.fixture.db.execute(
            "SELECT COUNT(*) FROM conversation_sessions").fetchone()[0])

    def test_sender_and_channel_are_isolated(self):
        adapters = (LocalMockAdapter({"alice": "user", "bob": "user"}),
                    LocalMockAdapter({"alice": "user"}, channel="desktop"))
        gateway, _ = self.gateway(harness_fixtures.SequencePlanner(
            PlanCandidate("needs_input", response="请补充。"),
            PlanCandidate("needs_input", response="请补充。"),
            PlanCandidate("needs_input", response="请补充。")), adapters)
        for channel, sender in (("local", "alice"), ("local", "bob"),
                                ("desktop", "alice")):
            self.assertEqual("waiting_input", gateway.receive(
                channel, self.message(sender=sender)).status)
        refs = [row[0] for row in self.fixture.db.execute(
            "SELECT harness_session_ref FROM conversation_sessions")]
        self.assertEqual(3, len(set(refs)))
        with self.assertRaises(ValueError):
            gateway.receive("local", {**self.message("m2"), "harness_session_ref": refs[0]})
        changed_identity, _ = self.gateway(harness_fixtures.SequencePlanner(),
                                           (LocalMockAdapter({"alice": "other"}),))
        with self.assertRaises(ValueError):
            changed_identity.receive("local", self.message("m3"))

    def test_bot_channels_return_only_conversation_text_and_status(self):
        adapters = tuple(LocalMockAdapter({"alice": "user"}, channel=name)
                         for name in ("wecom", "whatsapp", "web", "desktop"))
        planner = harness_fixtures.SequencePlanner(*(
            candidate for _ in adapters for candidate in (
                PlanCandidate("tool", "ai_research", "ai_research.search"),
                PlanCandidate("finish"))))
        gateway, _ = self.gateway(planner, adapters)
        for adapter in adapters:
            response = gateway.receive(adapter.channel, self.message())
            adapter.send_reply(response)
            self.assertEqual("completed", response.status)
            self.assertIn("不足以可靠判断哪些值得学习", response.text)
            self.assertEqual([response], adapter.sent_replies)
            if adapter.channel in {"wecom", "whatsapp"}:
                self.assertIsNone(response.task_ref)
                self.assertIsNone(response.trace_ref)
            else:
                self.assertIsNotNone(response.task_ref)
                self.assertIsNotNone(response.trace_ref)

    def test_duplicate_message_returns_cached_response_without_second_tool_call(self):
        gateway, _ = self.gateway(harness_fixtures.SequencePlanner(
            PlanCandidate("tool", "ai_research", "ai_research.search"),
            PlanCandidate("finish")))
        original = self.message()
        response = gateway.receive("local", original)
        self.assertEqual(response, gateway.receive("local", original))
        self.assertEqual(2, len(self.fixture.public.calls))
        with self.assertRaises(ValueError):
            gateway.receive("local", {**original, "text": "different request"})

    def test_in_progress_duplicate_does_not_reexecute(self):
        gateway, _ = self.gateway(harness_fixtures.SequencePlanner())
        payload = self.message()
        message = gateway.adapters["local"].normalize(payload)
        self.store.claim(message, "user", gateway.agent.create_session)
        self.assertEqual("processing", gateway.receive("local", payload).status)
        self.assertEqual([], self.fixture.public.calls)

    def test_agent_error_is_generic_and_cached(self):
        gateway, _ = self.gateway(harness_fixtures.SequencePlanner())
        class FailingAgent:
            def create_session(self, user_ref):
                return gateway.agent.create_session(user_ref)

            def interactive(self, session_id, user_ref, text):
                raise RuntimeError("secret provider diagnostic")

        failing = ConversationGateway(FailingAgent(), self.store,
                                      (LocalMockAdapter({"alice": "user"}),))
        with self.assertLogs('runtime.conversation.gateway', level='ERROR') as captured:
            response = failing.receive("local", self.message())
        self.assertIn('RuntimeError', captured.output[0])
        self.assertNotIn('secret', captured.output[0])
        self.assertEqual("error", response.status)
        self.assertNotIn("secret", response.text)
        self.assertIsNone(response.task_ref)
        self.assertIsNone(response.trace_ref)
        self.assertEqual(response, failing.receive("local", self.message()))

    def test_invalid_channel_message_is_rejected_before_session_creation(self):
        gateway, _ = self.gateway(harness_fixtures.SequencePlanner())
        with self.assertRaises(ValueError):
            gateway.receive("wecom", self.message())
        with self.assertRaises(ValueError):
            gateway.receive("local", {**self.message(), "received_at": "yesterday"})
        with self.assertRaises(ValueError):
            gateway.receive("local", self.message(sender="unknown"))
        self.assertEqual(0, self.fixture.db.execute(
            "SELECT COUNT(*) FROM conversation_sessions").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
