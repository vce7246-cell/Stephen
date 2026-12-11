"""Explicit memory lifecycle through authenticated conversation and Harness context."""

import json
import unittest
from io import BytesIO
from unittest.mock import patch

from runtime.conversation import ConversationGateway, ConversationStore, LocalMockAdapter
from runtime.harness import Harness, HarnessContext, HarnessGateway, HarnessStore, LLMPlanner
from runtime.harness.llm_client import OpenAICompatibleProvider, RESPONSE_SCHEMA
from runtime.memory import MemoryContextBuilder, MemoryManagementGateway, MemoryStore
from tests.runtime.test_harness_mvp import HarnessTests


class ResearchPlanner:
    def __init__(self):
        self.requests = []

    def complete_plan(self, request):
        self.requests.append(request)
        return json.dumps({"user_intent": "research", "goal": "learn",
                           "candidate_capability": "ai_research.search"})


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = HarnessTests("test_research_loop_context_trace_and_adapter")
        self.fixture.setUp()
        self.db = self.fixture.db
        self.memories = MemoryStore(self.db)
        self.model = ResearchPlanner()
        research = self.fixture.capabilities["ai_research"]
        research.preference_topics = lambda: (
            item.value if (item := self.memories.by_key(
                "user", "Preference", "ai_briefing.topics")) else None)
        planner = LLMPlanner(self.model, context_builder=MemoryContextBuilder(
            self.memories, "user"))
        harness = Harness(planner, ai_research=research, store=HarnessStore(self.db))
        agent = MemoryManagementGateway(HarnessGateway(harness), self.memories)
        self.gateway = ConversationGateway(agent, ConversationStore(self.db),
                                           (LocalMockAdapter({"alice": "user"}),))

    def tearDown(self):
        self.fixture.tearDown()

    def send(self, text, message_id):
        from datetime import datetime, timezone
        return self.gateway.receive("local", {
            "message_id": message_id, "sender_ref": "alice",
            "conversation_ref": "memory-test", "text": text,
            "received_at": datetime.now(timezone.utc).isoformat()})

    def test_write_research_read_disable_flow_and_existing_grant(self):
        written = self.send("以后 AI 简报优先关注 Agent、产品和 Coding。", "a")
        self.assertEqual("completed", written.status)
        memory = self.memories.by_key("user", "Preference", "ai_briefing.topics")
        self.assertEqual("Agent、产品和 Coding", memory.value)
        self.assertEqual("user_explicit", memory.source)
        self.assertEqual([], self.model.requests)

        answer = self.send("最近AI有什么更新？", "b")
        self.assertEqual("completed", answer.status)
        self.assertIn("不足以可靠判断哪些值得学习", answer.text)
        self.assertEqual(memory.memory_id,
                         self.model.requests[0]["retrieved_memory"][0]["memory_id"])
        self.assertEqual("Agent、产品和 Coding",
                         self.model.requests[0]["retrieved_memory"][0]["value"])
        self.assertEqual(2, len(self.fixture.public.calls))
        self.assertEqual(1, len(self.memories.list("user")))

        removed = self.send("不要再记这个偏好。", "c")
        self.assertEqual("completed", removed.status)
        self.assertEqual("disabled", self.memories.get("user", memory.memory_id).status)
        self.assertEqual((), self.memories.list("user"))
        context = HarnessContext("最近AI有什么更新？", (), (), ())
        self.assertEqual([], MemoryContextBuilder(self.memories, "user").build(
            context)["retrieved_memory"])

    def test_natural_memory_correction_and_withdrawal_stay_local(self):
        self.send("记住我的默认语言是中文", "natural-a")
        item = self.memories.by_key("user", "Preference", "response.language")
        corrected = self.send("把中文的回复偏好改成英文", "natural-b")
        self.assertEqual("completed", corrected.status)
        self.assertEqual("英文", self.memories.get("user", item.memory_id).value)
        withdrawn = self.send("忘掉关于英文的记忆", "natural-c")
        self.assertEqual("completed", withdrawn.status)
        self.assertEqual("disabled", self.memories.get("user", item.memory_id).status)
        self.assertEqual([], self.model.requests)

    def test_natural_memory_ambiguity_does_not_mutate(self):
        self.send("记住我的默认语言是中文", "ambiguous-a")
        self.send("记住我的偏好：中文", "ambiguous-b")
        reply = self.send("忘记关于中文的记忆", "ambiguous-c")
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual(2, len(self.memories.list("user")))
        self.assertEqual("waiting_input", self.send(
            "忘掉所有记忆", "ambiguous-d").status)
        self.assertEqual(2, len(self.memories.list("user")))

    def test_delete_erases_long_term_memory_after_withdrawal(self):
        self.send("记住我的默认语言是中文", "delete-a")
        memory = self.memories.by_key("user", "Preference", "response.language")
        self.send("停用记忆 " + memory.memory_id, "delete-b")
        self.assertEqual("disabled", self.memories.get("user", memory.memory_id).status)
        self.assertIn("已删除", self.send("删除记忆 " + memory.memory_id, "delete-c").text)
        self.assertIsNone(self.memories.get("user", memory.memory_id))
        self.assertEqual("waiting_input", self.send(
            "删除记忆 " + memory.memory_id, "delete-d").status)
        self.assertEqual((), self.memories.list("user"))

    def test_list_update_sensitive_and_user_isolation(self):
        self.send("记住我的默认语言是中文", "a")
        before = self.memories.by_key("user", "Preference", "response.language")
        self.assertIn("中文", self.send("列出我的偏好", "b").text)
        self.send("把这个偏好改成英文", "c")
        after = self.memories.by_key("user", "Preference", "response.language")
        self.assertEqual(before.memory_id, after.memory_id)
        self.assertEqual("英文", after.value)
        self.assertEqual((), self.memories.list("another-user"))
        self.assertFalse(self.memories.disable("another-user", after.memory_id))
        refusal = self.send("记住我的密码是secret-123", "d")
        self.assertIn("不能写入", refusal.text)
        self.assertEqual(1, len(self.memories.list("user")))

    def test_explicit_personal_fact_method_and_conclusion_use_relevant_context(self):
        for index, command in enumerate(("记住我的职业是产品经理",
                                         "记住我的工作领域是 AI 产品",
                                         "记住我的工作方法是先列验收标准再复盘",
                                         "记住我的可复用结论 模型路由：先检查数据边界")):
            self.assertEqual("completed", self.send(command, f"structured-{index}").status)
        fact = self.memories.by_key("user", "User", "profile.occupation")
        domain = self.memories.by_key("user", "User", "profile.work_domain")
        method = self.memories.by_key("user", "Knowledge", "work.method")
        conclusion = self.memories.by_key("user", "Knowledge", "work.conclusion.模型路由")
        self.assertEqual(("产品经理", "先列验收标准再复盘", "先检查数据边界"),
                         (fact.value, method.value, conclusion.value))
        self.assertEqual("AI 产品", domain.value)
        builder = MemoryContextBuilder(self.memories, "user")

        def selected(question):
            return [item["memory_id"] for item in builder.build(
                HarnessContext(question, (), (), ()))["retrieved_memory"]]
        self.assertEqual([], selected("今天天气如何"))
        self.assertEqual([fact.memory_id], selected("我的职业是什么"))
        self.assertEqual([domain.memory_id], selected("我的工作领域是什么"))
        self.assertEqual([method.memory_id], selected("我的工作方法是什么"))
        self.assertEqual([conclusion.memory_id], selected("模型路由的可复用结论是什么"))
        self.send("修正记忆 " + fact.memory_id + "：研究员", "fact-correct")
        self.assertEqual("研究员", self.memories.get("user", fact.memory_id).value)
        self.send("停用记忆 " + conclusion.memory_id, "conclusion-withdraw")
        self.assertEqual([], selected("模型路由的可复用结论是什么"))
        self.assertIn("不能写入", self.send("记住我的职业是密码管理员", "sensitive-fact").text)
        self.assertEqual((), self.memories.list("other-user"))

    def test_older_than_hundredth_personal_memory_is_manageable_and_retrievable(self):
        old = self.memories.save("user", "Knowledge", "work.conclusion.旧原则", "先做来源核对")
        self.db.execute("UPDATE memories SET updated_at='2020-01-01T00:00:00+00:00' "
                        "WHERE memory_id=?", (old.memory_id,))
        for index in range(104):
            self.memories.save("user", "Knowledge", f"work.conclusion.其他{index:03d}",
                               f"参考{index:03d}")
        listing = self.send("列出我的记忆 页 11", "page-11")
        self.assertEqual("completed", listing.status)
        self.assertIn("共 105 条", listing.text)
        self.assertIn(old.memory_id, listing.text)
        self.assertEqual("waiting_input", self.send("列出我的记忆 页 12", "page-12").status)
        builder = MemoryContextBuilder(self.memories, "user")
        selected = builder.build(HarnessContext("旧原则是什么", (), (), ()))
        self.assertEqual([old.memory_id], [m["memory_id"] for m in selected["retrieved_memory"]])
        self.assertEqual("completed", self.send(
            "修正记忆 " + old.memory_id + "：先做人工复核", "correct-old").status)
        self.assertEqual("先做人工复核", self.memories.get("user", old.memory_id).value)
        self.assertEqual("completed", self.send("停用记忆 " + old.memory_id, "disable-old").status)
        self.assertEqual([], builder.build(HarnessContext(
            "旧原则是什么", (), (), ()))["retrieved_memory"])

    def test_list_with_negative_constraints_never_mutates_memory(self):
        empty = self.send("列出我的记忆，不要新增或删除。", "list-empty")
        self.assertEqual("completed", empty.status)
        self.assertIn("没有相关", empty.text)
        self.assertEqual((), self.memories.list("user"))
        self.send("记住我的默认语言是中文", "save-language")
        for index, request in enumerate(("列出我的记忆，不要新增或删除",
                                         "请列出我的偏好，不要修改或删除")):
            with self.subTest(request=request):
                listed = self.send(request, f"list-{index}")
                self.assertEqual("completed", listed.status)
                self.assertIn("中文", listed.text)
                self.assertEqual(1, len(self.memories.list("user")))
        mixed = self.send("列出我的记忆，并删除所有记忆", "unsafe-mixed")
        self.assertEqual("waiting_input", mixed.status)
        self.assertEqual(1, len(self.memories.list("user")))
        self.assertEqual((), self.memories.list("another-user"))

    def test_ambiguous_delete_and_external_results_do_not_persist(self):
        self.send("记住我的默认语言是中文", "a")
        self.send("记住我的偏好：简洁", "b")
        reply = self.send("不要再记这个偏好", "c")
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual(2, len(self.memories.list("user")))
        item = self.memories.list("user")[0]
        self.send("删除记忆 " + item.memory_id, "d")
        self.assertIsNone(self.memories.get("user", item.memory_id))

    def test_memory_does_not_bypass_research_grant(self):
        self.send("以后 AI 简报优先关注 Agent、产品和 Coding。", "a")
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        answer = self.send("最近AI有什么更新？", "b")
        self.assertEqual("blocked", answer.status)
        self.assertEqual([], self.fixture.public.calls)
        self.assertEqual(1, len(self.memories.list("user")))

    def test_context_selects_at_most_three_relevant_memories(self):
        for index in range(6):
            self.memories.save("user", "Preference", f"ai.topic.{index}",
                               f"AI 偏好 {index}")
        self.memories.save("user", "Project", "project.name", "unrelated")
        context = HarnessContext("我的 AI 偏好是什么", (), (), ())
        data = MemoryContextBuilder(self.memories, "user", max_input_chars=1000).build(context)
        self.assertLessEqual(len(data["retrieved_memory"]), 3)
        self.assertTrue(all(item["source"] == "user_explicit"
                            for item in data["retrieved_memory"]))
        self.assertFalse(any(item["category"] == "Project"
                             for item in data["retrieved_memory"]))

    def test_explicit_future_preference_phrases(self):
        self.send("以后回答尽量简洁", "a")
        self.assertEqual("尽量简洁", self.memories.by_key(
            "user", "Preference", "response.preference").value)
        self.send("从现在开始用中文回复", "b")
        self.assertEqual("中文", self.memories.by_key(
            "user", "Preference", "response.language").value)

    def test_response_preference_reaches_unrelated_ordinary_questions(self):
        preference = self.memories.save(
            "user", "Preference", "response.preference", "回复时先给结论，再列两点理由")
        self.memories.save("another-user", "Preference", "response.preference", "只用英文回复")
        for question in ("什么是番茄工作法？", "解释一下光合作用", "讲讲递归的基本概念"):
            with self.subTest(question=question):
                context = MemoryContextBuilder(self.memories, "user").build(
                    HarnessContext(question, (), (), ()))
                self.assertEqual([preference.memory_id], [
                    item["memory_id"] for item in context["retrieved_memory"]])
                self.assertNotIn("只用英文回复", str(context))
        other = MemoryContextBuilder(self.memories, "another-user").build(
            HarnessContext("什么是番茄工作法？", (), (), ()))
        self.assertNotIn(preference.memory_id, str(other))
        self.assertEqual("只用英文回复", other["retrieved_memory"][0]["value"])
        self.memories.disable("user", preference.memory_id)
        disabled = MemoryContextBuilder(self.memories, "user").build(
            HarnessContext("解释一下光合作用", (), (), ()))
        self.assertEqual([], disabled["retrieved_memory"])
        self.assertEqual(2, self.db.execute("SELECT count(*) FROM memories").fetchone()[0])

    def test_explicit_reply_language_reaches_unrelated_question_and_can_be_withdrawn(self):
        language = self.memories.save("user", "Preference", "response.language", "中文")
        context = MemoryContextBuilder(self.memories, "user").build(
            HarnessContext("解释一下递归", (), (), ()))
        self.assertEqual([language.memory_id], [item["memory_id"] for item in
                         context["retrieved_memory"]])
        self.assertEqual("personal", context["retrieved_memory"][0]["scope"])
        self.memories.disable("user", language.memory_id)
        after = MemoryContextBuilder(self.memories, "user").build(
            HarnessContext("解释一下递归", (), (), ()))
        self.assertEqual([], after["retrieved_memory"])

    def test_response_preference_stays_in_direct_reply_path(self):
        class DirectModel:
            def __init__(self):
                self.requests = []

            def complete_plan(self, request):
                raise AssertionError("ordinary questions must use direct response")

            def complete_response(self, request):
                self.requests.append(request)
                return json.dumps({"response": "结论：一种时间管理方法。\n1. 集中工作。\n2. 定时休息。"})

        model = DirectModel()
        store = MemoryStore(self.db)
        harness = Harness(LLMPlanner(model, context_builder=MemoryContextBuilder(
            store, "user")), ai_research=self.fixture.capabilities["ai_research"],
            store=HarnessStore(self.db))
        gateway = ConversationGateway(MemoryManagementGateway(HarnessGateway(harness), store),
                                      ConversationStore(self.db),
                                      (LocalMockAdapter({"bob": "user"}),))
        from datetime import datetime, timezone
        gateway.receive("local", {"message_id": "direct-save", "sender_ref": "bob",
                        "conversation_ref": "ordinary", "text":
                        "记住我的回答偏好：回复时先给结论，再列两点理由。",
                        "received_at": datetime.now(timezone.utc).isoformat()})
        for index, question in enumerate(("什么是番茄工作法？", "解释一下光合作用")):
            reply = gateway.receive("local", {"message_id": f"direct-{index}",
                        "sender_ref": "bob", "conversation_ref": "ordinary", "text": question,
                        "received_at": datetime.now(timezone.utc).isoformat()})
            self.assertEqual("completed", reply.status)
            self.assertEqual("response.preference", model.requests[-1]["retrieved_memory"][0]["key"])
        gateway.receive("local", {"message_id": "language-save", "sender_ref": "bob",
                        "conversation_ref": "ordinary", "text": "以后用中文回复",
                        "received_at": datetime.now(timezone.utc).isoformat()})
        reply = gateway.receive("local", {"message_id": "new-session-question",
                        "sender_ref": "bob", "conversation_ref": "another-session",
                        "text": "解释一下递归", "received_at": datetime.now(timezone.utc).isoformat()})
        self.assertEqual("completed", reply.status)
        self.assertEqual({"response.preference", "response.language"},
                         {item["key"] for item in model.requests[-1]["retrieved_memory"]})

    def test_response_instruction_applies_only_to_explicit_preference(self):
        class Response(BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        provider = OpenAICompatibleProvider("https://model.example/chat/completions", "model", "key")
        completion = json.dumps({"choices": [{"message": {"content":
                                 json.dumps({"response": "ok"})}}]}).encode()
        with patch("runtime.harness.llm_client.request.urlopen",
                   return_value=Response(completion)) as send:
            provider.complete({"retrieved_memory": [{"category": "Preference",
                "key": "response.preference", "value": "回复时先给结论，再列两点理由",
                "source": "user_explicit"}]}, RESPONSE_SCHEMA, timeout=1, max_output_tokens=100)
        instruction = json.loads(send.call_args.args[0].data)["messages"][0]["content"]
        self.assertIn("response.preference", instruction)
        self.assertIn("user_explicit", instruction)
        self.assertIn("response.language", instruction)
        self.assertIn("current user request specifies a different language", instruction)


if __name__ == "__main__":
    unittest.main()
