"""LLM planning stays inside the existing Harness capability boundary."""

import json
import time
import unittest
from io import BytesIO
from unittest.mock import patch

from runtime.harness import (CapabilityInfo, ContextBuilder, ConversationTurn,
                             HarnessContext, LLMClient, LLMClientError, LLMPlanner,
                             MockPlanner, PlanCandidate, PlanValidationError,
                             ToolObservation, OpenAICompatibleProvider)
from runtime.harness.llm_client import LLMInputError
from tests.runtime.test_harness_mvp import HarnessTests


class Provider:
    def __init__(self, value=None, error=None, delay=0):
        self.value, self.error, self.delay = value, error, delay
        self.calls = []

    def complete(self, prompt, schema, *, timeout, max_output_tokens):
        self.calls.append((prompt, schema, timeout, max_output_tokens))
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return self.value


def plan(choice):
    return json.dumps({"user_intent": "read mail", "goal": "summarize mail",
                       "candidate_capability": choice})


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.context = HarnessContext(
            "查看今天邮件", (ConversationTurn("1", "user", "查看今天邮件", "task"),),
            (CapabilityInfo("gmail", "gmail.read", "gmail-read"),),
            (ToolObservation("gmail.read", "ok", "mail summary"),), "running")

    def test_structured_output_maps_only_listed_capability(self):
        provider = Provider(plan("gmail.read"))
        planner = LLMPlanner(LLMClient(provider))
        self.assertEqual(PlanCandidate("tool", "gmail", "gmail.read"),
                         planner.propose(self.context))
        self.assertEqual("running", provider.calls[0][0]["task_state"])
        self.assertEqual(["user_intent", "goal", "candidate_capability"],
                         provider.calls[0][1]["required"])

    def test_separate_response_model_keeps_planner_contract(self):
        class PlanOnly:
            calls = 0

            def complete_plan(self, request):
                self.calls += 1
                return plan("gmail.read")

        class ResponseOnly:
            calls = 0

            def complete_response(self, request):
                self.calls += 1
                return json.dumps({"response": "你好"})

        plan_model, response_model = PlanOnly(), ResponseOnly()
        planner = LLMPlanner(plan_model, response_model=response_model)
        self.assertEqual("gmail.read", planner.propose(self.context).tool_id)
        self.assertEqual("你好", planner.respond(self.context))
        self.assertEqual((1, 1), (plan_model.calls, response_model.calls))

    def test_direct_response_fallback_requires_consent_and_sends_only_current_question(self):
        primary = Provider(error=RuntimeError("provider unavailable"))
        alternate = Provider(json.dumps({"response": "2"}))
        consent = False
        planner = LLMPlanner(
            LLMClient(primary, provider_id="local-proxy"),
            independent_response_model=LLMClient(alternate, provider_id="independent"),
            response_fallback_allowed=lambda context: consent)
        with self.assertRaises(LLMClientError):
            planner.respond(self.context)
        self.assertEqual([], alternate.calls)
        consent = True
        self.assertEqual("2", planner.respond(self.context))
        self.assertEqual("fallback", planner.route_decision()[2])
        self.assertEqual("provider_unavailable", planner.route_decision()[3])
        sent = alternate.calls[0][0]
        self.assertEqual(self.context.current_user_message, sent["current_user_message"])
        self.assertEqual([], sent["session_context"])
        self.assertEqual([], sent["capability_context"])
        self.assertEqual([], sent["previous_tool_summaries"])

    def test_invalid_output_and_extra_parameters_rejected(self):
        for value in ('not json', plan("calendar.write"),
                      '{"user_intent":"x","goal":"y","candidate_capability":"gmail.read","query":"secret"}',
                      '{"user_intent":"","goal":"y","candidate_capability":"gmail.read"}'):
            with self.subTest(value=value), self.assertRaises(PlanValidationError):
                LLMPlanner(LLMClient(Provider(value))).propose(self.context)

    def test_context_includes_state_and_bounded_summaries(self):
        context = HarnessContext("request", tuple(
            ConversationTurn(str(i), "user", "x" * 300, "task") for i in range(12)),
            self.context.capability_context, tuple(
                ToolObservation("gmail.read", "ok", "y" * 2000) for _ in range(6)),
            "running")
        built = ContextBuilder(max_input_chars=2000).build(context)
        self.assertEqual("request", built["current_user_message"])
        self.assertEqual("running", built["task_state"])
        self.assertEqual("gmail.read", built["capability_context"][0]["tool_id"])
        self.assertLessEqual(len(json.dumps(built, ensure_ascii=False)), 2000)
        self.assertLessEqual(len(built["previous_tool_summaries"]), 4)
        self.assertGreaterEqual(built["context_selection"]["session_turns_omitted"], 4)
        self.assertGreaterEqual(built["context_selection"]["tool_results_omitted"], 2)
        self.assertEqual(len(built["previous_tool_summaries"]),
                         built["context_selection"]["tool_results_shortened"])

    def test_context_build_failure_does_not_reuse_previous_compression_notice(self):
        planner = LLMPlanner(LLMClient(Provider(plan("gmail.read"))))
        compressed = HarnessContext(
            "request", tuple(ConversationTurn(str(i), "user", "text", "task")
                             for i in range(12)), self.context.capability_context, ())
        planner.propose(compressed)
        self.assertIsNotNone(planner.context_notice())
        invalid = HarnessContext("x" * 7000, (), self.context.capability_context, ())
        with self.assertRaises(ValueError):
            planner.propose(invalid)
        self.assertIsNone(planner.context_notice())

    def test_provider_timeout_and_safe_fallback(self):
        client = LLMClient(Provider(plan("gmail.read"), delay=.1), timeout=.01)
        with self.assertRaises(LLMClientError):
            client.complete_plan({"current_user_message": "test"})
        fallback = MockPlanner(PlanCandidate("needs_input", response="稍后重试"))
        planner = LLMPlanner(LLMClient(Provider(error=OSError("offline"))), fallback=fallback)
        self.assertEqual("needs_input", planner.propose(self.context).kind)
        self.assertEqual(1, len(fallback.contexts))

    def test_luna_falls_back_to_sol_for_provider_or_schema_failure_only(self):
        for primary_value, primary_error, category in (
                (None, OSError("offline"), "provider"),
                ("not json", None, "schema")):
            with self.subTest(category=category):
                primary = Provider(primary_value, error=primary_error)
                fallback = Provider(plan("gmail.read"))
                planner = LLMPlanner(
                    LLMClient(primary, model_id="gpt-6-luna"),
                    fallback_model=LLMClient(fallback, model_id="gpt-6-sol"))
                with self.assertLogs("runtime.conversation.timing", level="INFO") as captured:
                    result = planner.propose(self.context)
                self.assertEqual("gmail.read", result.tool_id)
                self.assertEqual((1, 1), (len(primary.calls), len(fallback.calls)))
                attempts = [record for record in captured.records
                            if record.msg == "conversation.model_attempt"]
                self.assertEqual(
                    [("planner", "gpt-6-luna", category),
                     ("planner", "gpt-6-sol", "none")],
                    [(r.model_role, r.model_id, r.failure_category) for r in attempts])
                self.assertTrue(all(r.duration_ms >= 0 for r in attempts))
                self.assertNotIn("查看今天邮件", str([r.__dict__ for r in attempts]))

    def test_approved_personal_fallback_excludes_private_turns_tool_results_and_memory(self):
        from runtime.conversation.wecom_dev import _personal_fallback_context
        from dataclasses import replace

        primary = Provider(error=OSError("offline"))
        alternate = Provider(plan("gmail.read"))
        planner = LLMPlanner(LLMClient(primary), fallback_model=LLMClient(alternate),
                             fallback_context_allowed=_personal_fallback_context)
        for context, request_memory in (
                (self.context, False),
                (replace(self.context, tool_results=(), session_context=(
                    ConversationTurn("private", "user", "secret", "task", True),)), False),
                (replace(self.context, tool_results=()), True)):
            with self.subTest(private=context.session_context[0].private,
                              memory=request_memory):
                if request_memory:
                    class MemoryBuilder(ContextBuilder):
                        def build(self, context):
                            return super().build(context) | {"retrieved_memory": ["secret"]}
                    planner.context_builder = MemoryBuilder()
                else:
                    planner.context_builder = ContextBuilder()
                with self.assertRaises(LLMClientError):
                    planner.propose(context)
        self.assertEqual([], alternate.calls)
        planner.context_builder = ContextBuilder()
        public = replace(self.context, tool_results=())
        self.assertEqual("gmail.read", planner.propose(public).tool_id)
        self.assertEqual(1, len(alternate.calls))

    def test_task_planner_skips_stale_route_on_deterministic_task(self):
        from runtime.tasks.planner import TaskPlanner

        delegate = LLMPlanner(LLMClient(Provider(plan("gmail.read")),
                                        model_id="first", provider_id="local-proxy"))
        wrapper = TaskPlanner(delegate)
        self.assertEqual("gmail.read", wrapper.propose(self.context).tool_id)
        self.assertIsNotNone(wrapper.route_decision())
        task_context = HarnessContext(
            "我还有什么待办？", (),
            (CapabilityInfo("task-reminder", "task.list", "task-list"),), ())
        self.assertEqual("task.list", wrapper.propose(task_context).tool_id)
        self.assertIsNone(wrapper.route_decision())

    def test_invalid_capability_and_valid_needs_input_do_not_fall_back(self):
        for value, expected in ((plan("calendar.write"), "invalid"),
                                (plan("needs_input"), "needs_input")):
            with self.subTest(expected=expected):
                fallback = Provider(plan("gmail.read"))
                planner = LLMPlanner(LLMClient(Provider(value)),
                                     fallback_model=LLMClient(fallback))
                if expected == "invalid":
                    with self.assertRaises(PlanValidationError):
                        planner.propose(self.context)
                else:
                    self.assertEqual("needs_input", planner.propose(self.context).kind)
                self.assertEqual([], fallback.calls)

    def test_selected_planning_sends_only_current_request_and_capabilities(self):
        primary, independent = Provider(plan("gmail.read")), Provider(plan("gmail.read"))
        planner = LLMPlanner(LLMClient(primary, provider_id="local-proxy"),
                             fallback_model=LLMClient(independent, provider_id="other"),
                             planning_route=lambda context, request: "user_default")
        self.assertEqual("gmail.read", planner.propose(self.context).tool_id)
        self.assertEqual([], primary.calls)
        sent = independent.calls[0][0]
        self.assertEqual([], sent["session_context"])
        self.assertEqual([], sent["previous_tool_summaries"])
        self.assertEqual("查看今天邮件", sent["current_user_message"])
        self.assertEqual("gmail.read", sent["capability_context"][0]["tool_id"])
        self.assertEqual("planning_default", planner.route_decision()[3])

    def test_explicit_planning_strips_control_prefix_and_does_not_retry_locally(self):
        primary, independent = Provider(plan("gmail.read")), Provider(plan("gmail.read"))
        planner = LLMPlanner(LLMClient(primary, provider_id="local-proxy"),
                             fallback_model=LLMClient(independent, provider_id="other"),
                             planning_route=lambda context, request: "user_request")
        context = HarnessContext("用独立模型规划：查看今天邮件", (), self.context.capability_context, ())
        self.assertEqual("gmail.read", planner.propose(context).tool_id)
        self.assertEqual("查看今天邮件", independent.calls[0][0]["current_user_message"])
        self.assertEqual("planning_request", planner.route_decision()[3])
        self.assertEqual([], primary.calls)

    def test_input_limit_does_not_use_planner_fallback(self):
        class OversizedInput:
            def complete_plan(self, request):
                raise LLMInputError("input limit")

        fallback = Provider(plan("gmail.read"))
        planner = LLMPlanner(OversizedInput(), fallback_model=LLMClient(fallback))
        with self.assertRaises(LLMInputError):
            planner.propose(self.context)
        self.assertEqual([], fallback.calls)

    def test_input_token_limit(self):
        with self.assertRaises(LLMClientError):
            LLMClient(Provider(), max_input_tokens=100).complete_plan({"text": "x" * 401})

    def test_http_adapter_sends_schema_and_reads_completion(self):
        class Response(BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        completion = json.dumps({"choices": [{"message": {"content": plan("gmail.read")}}]})
        provider = OpenAICompatibleProvider("https://model.example/chat/completions", "model", "key")
        with patch("runtime.harness.llm_client.request.urlopen",
                   return_value=Response(completion.encode())) as send:
            self.assertEqual("gmail.read", json.loads(
                LLMClient(provider).complete_plan({"message": "mail"}))[
                    "candidate_capability"])
        request = send.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual("json_schema", body["response_format"]["type"])
        self.assertEqual(300, body["max_completion_tokens"])

    def test_json_object_planning_uses_deepseek_payload(self):
        class Response:
            def __init__(self, content):
                self.content = content
            def read(self):
                return self.content
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return None
        completion = json.dumps({"choices": [{"message": {"content": plan("finish")}}]})
        provider = OpenAICompatibleProvider(
            "https://api.deepseek.com/chat/completions", "deepseek-v4-flash", "synthetic",
            json_object_planning=True)
        with patch("runtime.harness.llm_client.request.urlopen",
                   return_value=Response(completion.encode())) as send:
            result = json.loads(LLMClient(provider).complete_plan({"message": "synthetic"}))
        self.assertEqual("finish", result["candidate_capability"])
        body = json.loads(send.call_args.args[0].data)
        self.assertEqual({"type": "json_object"}, body["response_format"])
        self.assertIn("If no tool_id is listed, select finish unless more user information "
                      "is essential; then select needs_input.",
                      body["messages"][0]["content"])
        self.assertEqual({"type": "disabled"}, body["thinking"])
        self.assertEqual(300, body["max_tokens"])
        self.assertNotIn("max_completion_tokens", body)
        with self.assertRaisesRegex(ValueError, "limited to planning"):
            provider.complete({}, {"type": "object"}, timeout=1, max_output_tokens=50)

    def test_deepseek_project_response_uses_json_object_and_local_refs(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return None
            def read(self):
                return json.dumps({"choices": [{"message": {"content": json.dumps({
                    "response": "合成项目答复", "source_refs": ["evidence-1"]})}}]}).encode()
        provider = OpenAICompatibleProvider(
            "https://api.deepseek.com/chat/completions", "deepseek-v4-flash", "synthetic",
            json_object_planning=True, json_object_response=True, json_object_project=True)
        with patch("runtime.harness.llm_client.request.urlopen", return_value=Response()) as send:
            response = json.loads(LLMClient(provider).complete_project_response({"request": "合成"}))
        self.assertEqual(["evidence-1"], response["source_refs"])
        body = json.loads(send.call_args.args[0].data)
        self.assertEqual({"type": "json_object"}, body["response_format"])
        self.assertEqual(300, body["max_tokens"])

    def test_deepseek_json_object_reply_uses_local_response_validation(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return None
            def read(self):
                return json.dumps({"choices": [{"message": {"content":
                    json.dumps({"response": "synthetic answer"})}}]}).encode()
        provider = OpenAICompatibleProvider(
            "https://api.deepseek.com/chat/completions", "deepseek-v4-flash", "synthetic",
            json_object_planning=True, json_object_response=True)
        with patch("runtime.harness.llm_client.request.urlopen", return_value=Response()) as send:
            client = LLMClient(provider)
            self.assertEqual("synthetic answer", json.loads(client.complete_response(
                {"current_user_message": "synthetic"}))["response"])
        body = json.loads(send.call_args.args[0].data)
        self.assertEqual({"type": "json_object"}, body["response_format"])
        self.assertEqual({"type": "disabled"}, body["thinking"])
        self.assertEqual(300, body["max_tokens"])

    def test_http_endpoint_is_limited_to_loopback(self):
        OpenAICompatibleProvider("http://localhost:8317/v1/chat/completions", "model", "key")
        with self.assertRaises(ValueError):
            OpenAICompatibleProvider("http://model.example/v1/chat/completions", "model", "key")


class HarnessRouteTests(HarnessTests):
    def test_fallback_route_is_persisted_without_prompt_or_key(self):
        primary = Provider(error=OSError("offline"))
        alternate = Provider(plan("needs_input"))
        planner = LLMPlanner(LLMClient(primary, model_id="first", provider_id="local-proxy"),
                             fallback_model=LLMClient(alternate, model_id="second",
                                                      provider_id="other-provider"))
        from runtime.harness import HarnessGateway, HarnessStore
        harness = self.harness(planner, store=HarnessStore(self.db))
        session = harness.create_session("user")
        result = HarnessGateway(harness).interactive(session, "user", "查看今天邮件")
        task = result.task_id
        self.assertIn("other-provider/second", result.text)
        self.assertIn("主模型不可用", result.text)
        routes = [event for event in harness.trace(session, "user", task)
                  if event.event_type == "model.route"]
        self.assertEqual(1, len(routes))
        self.assertEqual(("fallback", "other-provider", "second", "provider_unavailable"),
                         (routes[0].status, routes[0].skill,
                          routes[0].tool_id, routes[0].reason_code))
        self.assertNotIn("查看今天邮件", str(routes))
        from runtime.cli.__main__ import execute
        from runtime.scope.store import ScopeStore

        response, _ = execute(self.db, "user", "local-sid", "最近模型路由", None, None)
        self.assertIn("other-provider/second｜已切换｜原因：提供方不可用", response.text)
        self.assertNotIn("查看今天邮件", response.text)
        other, _ = execute(self.db, "other", "other-sid", "最近模型路由", None, None)
        self.assertIn("暂无", other.text)
        project = ScopeStore(self.db).create("user", "Private project")
        ScopeStore(self.db).select("user", project.project_id)
        scoped, _ = execute(self.db, "user", "local-sid", "最近模型路由", None, None)
        self.assertEqual("completed", scoped.status)
        self.assertIn("暂无项目模型路由记录", scoped.text)
        self.assertNotIn("other-provider", scoped.text)


    def test_explicit_planning_uses_planner_even_for_ordinary_text(self):
        from runtime.harness import HarnessStore
        primary, independent = Provider(plan("finish")), Provider(plan("finish"))
        planner = LLMPlanner(LLMClient(primary, provider_id="local-proxy"),
                             fallback_model=LLMClient(independent, provider_id="other"),
                             planning_route=lambda context, request: "user_request")
        harness = self.harness(planner, store=HarnessStore(self.db))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "用独立模型规划：写一个合成方案")
        result = harness.continue_task(session, "user", task)
        self.assertEqual("blocked", result.state)
        self.assertEqual([], primary.calls)
        self.assertEqual("写一个合成方案", independent.calls[0][0]["current_user_message"])
        routes = [event for event in harness.trace(session, "user", task)
                  if event.event_type == "model.route"]
        self.assertEqual(("selected", "planning_request"),
                         (routes[0].status, routes[0].reason_code))

    def test_explicit_independent_planning_scope_denial_explains_next_step(self):
        from runtime.harness import HarnessStore
        primary, independent = Provider(plan("finish")), Provider(plan("finish"))
        planner = LLMPlanner(LLMClient(primary, provider_id="local-proxy"),
                             fallback_model=LLMClient(independent, provider_id="other"),
                             planning_route=lambda context, request: "denied")
        harness = self.harness(planner, store=HarnessStore(self.db))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "用独立模型规划：我的密码是abc")
        result = harness.continue_task(session, "user", task)
        self.assertEqual("blocked", result.state)
        self.assertIn("授权或当前数据范围不允许", result.text)
        self.assertEqual([], primary.calls)
        self.assertEqual([], independent.calls)

    def test_direct_response_route_is_audited(self):
        from runtime.harness import HarnessStore
        model = LLMClient(Provider(json.dumps({"response": "你好"})),
                          model_id="reply", provider_id="local-proxy")
        harness = self.harness(LLMPlanner(model), store=HarnessStore(self.db))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "你好")
        self.assertEqual("completed", harness.continue_task(session, "user", task).state)
        routes = [event for event in harness.trace(session, "user", task)
                  if event.event_type == "model.route"]
        self.assertEqual(("primary", "local-proxy", "reply"),
                         (routes[0].status, routes[0].skill, routes[0].tool_id))


class HarnessPermissionTests(HarnessTests):
    def test_fallback_selection_still_respects_grant(self):
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        planner = LLMPlanner(LLMClient(Provider("not json")), fallback_model=LLMClient(
            Provider(plan("ai_research.search"))))
        harness = self.harness(planner)
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "今天AI领域有什么更新")
        result = harness.continue_task(session, "user", task)
        self.assertEqual("blocked", result.state)
        self.assertEqual([], self.public.calls)
        self.assertEqual("tool_unavailable", harness.trace(session, "user", task)[-1].reason_code)

    def test_llm_selection_does_not_bypass_revoked_grant(self):
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        harness = self.harness(LLMPlanner(LLMClient(Provider(plan("ai_research.search")))))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "今天AI领域有什么更新")
        result = harness.continue_task(session, "user", task)
        self.assertEqual("blocked", result.state)
        self.assertEqual([], self.public.calls)
        self.assertEqual("tool_unavailable", harness.trace(session, "user", task)[-1].reason_code)

    def test_llm_client_drives_validated_harness_path(self):
        class SequenceProvider(Provider):
            def __init__(self):
                super().__init__()
                self.responses = [plan("gmail.read"), plan("finish")]

            def complete(self, prompt, schema, *, timeout, max_output_tokens):
                self.calls.append(prompt)
                return self.responses.pop(0)

        provider = SequenceProvider()
        harness = self.harness(LLMPlanner(LLMClient(provider)))
        session = harness.create_session("user")
        task = harness.append_turn(session, "user", "查看今天邮件")
        result = harness.continue_task(session, "user", task)
        self.assertEqual("completed", result.state)
        self.assertEqual(["list", "get"], self.mail.calls)
        self.assertEqual("gmail.read", provider.calls[1]["previous_tool_summaries"][0]["tool_id"])

    def test_model_cannot_select_unlisted_or_unmatched_tool(self):
        for choice in ("calendar.write", "ai_research.search"):
            with self.subTest(choice=choice):
                planner = LLMPlanner(LLMClient(Provider(plan(choice))))
                harness = self.harness(planner)
                session = harness.create_session("user")
                task = harness.append_turn(session, "user", "查看今天邮件")
                result = harness.continue_task(session, "user", task)
                self.assertEqual("blocked", result.state)
                self.assertEqual([], self.mail.calls)
                self.assertEqual("invalid_plan" if choice == "calendar.write" else
                                 "unapproved_tool", harness.trace(session, "user", task)[-1].reason_code)


if __name__ == "__main__":
    unittest.main()

