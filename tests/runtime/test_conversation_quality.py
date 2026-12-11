"""Focused fast-path, synthesis, cache and duration-only observations."""

import json
import unittest

from runtime.conversation import ConversationGateway, ConversationStore, LocalMockAdapter
from runtime.harness import HarnessGateway, HarnessStore, LLMPlanner
from runtime.timing import _DurationFormatter


class DirectModel:
    def __init__(self):
        self.direct_calls = 0
        self.plan_calls = 0

    def complete_response(self, request):
        self.direct_calls += 1
        return json.dumps({"response": "你好，我们可以从基础概念开始。"})

    def complete_plan(self, request):
        self.plan_calls += 1
        return json.dumps({"user_intent": "research", "goal": "learn",
                           "candidate_capability": "ai_research.search"
                           if self.plan_calls == 1 else "finish"})


class ConversationQualityTests(unittest.TestCase):
    def setUp(self):
        from tests.runtime.test_harness_mvp import HarnessTests
        self.fixture = HarnessTests("test_research_loop_context_trace_and_adapter")
        self.fixture.setUp()
        self.db, self.public = self.fixture.db, self.fixture.public

    def tearDown(self):
        self.fixture.tearDown()

    def _gateway(self, model):
        harness = self.fixture.harness(LLMPlanner(model), store=HarnessStore(self.db))
        gateway = ConversationGateway(HarnessGateway(harness), ConversationStore(self.db),
                                      (LocalMockAdapter({"alice": "user"}),))
        return gateway, harness

    @staticmethod
    def _message(text, message_id):
        from datetime import datetime, timezone
        return {"message_id": message_id, "sender_ref": "alice",
                "conversation_ref": "conversation", "text": text,
                "received_at": datetime.now(timezone.utc).isoformat()}

    def test_ordinary_conversation_uses_one_direct_call_and_safe_timing(self):
        model = DirectModel()
        gateway, harness = self._gateway(model)
        with self.assertLogs("runtime.conversation.timing", level="INFO") as captured:
            response = gateway.receive("local", self._message("你好，解释一下机器学习", "m1"))
        self.assertEqual("completed", response.status)
        self.assertEqual((1, 0), (model.direct_calls, model.plan_calls))
        self.assertEqual([], self.public.calls)
        attempts = [record for record in captured.records
                    if record.msg == "conversation.model_attempt"]
        self.assertEqual(1, len(attempts))
        self.assertEqual({"model_role", "model_id", "duration_ms", "failure_category"},
                         set(json.loads(_DurationFormatter().format(attempts[0]))))
        self.assertEqual("response", attempts[0].model_role)
        self.assertNotIn("机器学习", _DurationFormatter().format(attempts[0]))
        stages = [record for record in captured.records if hasattr(record, "stage")]
        names = {record.stage for record in stages}
        self.assertTrue({"conversation_gateway", "context_build", "planner_model",
                         "final_synthesis"} <= names)
        for record in stages:
            self.assertGreaterEqual(record.duration_ms, 0)
            self.assertNotIn("机器学习", str(record.__dict__))
        session = self.db.execute("SELECT harness_session_ref FROM conversation_sessions").fetchone()[0]
        self.assertIn("response.direct", [event.event_type for event in
                                    harness.trace(session, "user", response.task_ref)])

    def test_long_conversation_discloses_context_compression(self):
        model = DirectModel()
        gateway, harness = self._gateway(model)
        response = None
        for index in range(6):
            response = gateway.receive("local", self._message(
                f"解释基础概念{index}", f"compression-{index}"))
        self.assertEqual("completed", response.status)
        self.assertIn("本次上下文已压缩", response.text)
        self.assertIn("省略会话", response.text)
        session = self.db.execute(
            "SELECT harness_session_ref FROM conversation_sessions").fetchone()[0]
        events = harness.trace(session, "user", response.task_ref)
        self.assertIn("context.compressed", [event.event_type for event in events])
        self.assertNotIn("解释基础概念0", str(events))
        payload = json.loads(self.db.execute(
            "SELECT payload_json FROM harness_tasks WHERE task_id=?",
            (response.task_ref,)).fetchone()[0])
        self.assertIn("省略会话", payload["context_notice"])
        self.assertNotIn("解释基础概念0", payload["context_notice"])

    def test_tool_request_keeps_harness_validation_and_permission_boundary(self):
        model = DirectModel()
        gateway, _ = self._gateway(model)
        with self.assertLogs("runtime.conversation.timing", level="INFO") as captured:
            response = gateway.receive("local", self._message("最近AI有无更新？", "m2"))
        self.assertEqual("completed", response.status)
        self.assertEqual((0, 2), (model.direct_calls, model.plan_calls))
        self.assertEqual(2, len(self.public.calls))
        stages = {record.stage for record in captured.records if hasattr(record, "stage")}
        self.assertTrue({"tool_execution", "planner_round_1", "planner_round_2"} <= stages)
        self.assertTrue(all(record.duration_ms >= 0 for record in captured.records))
        self.assertNotIn("最近AI有无更新", str([record.__dict__ for record in captured.records]))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        model.plan_calls = 0
        denied = gateway.receive("local", self._message("最近AI有无更新？", "m3"))
        self.assertEqual("blocked", denied.status)
        self.assertEqual(2, len(self.public.calls))
        self.assertEqual(0, model.direct_calls)


class ResearchQualityTests(unittest.TestCase):
    def setUp(self):
        from tests.runtime.test_ai_research_capability import AIResearchTests
        self.fixture = AIResearchTests("test_search_intent_mapping_dedup_and_citations")
        self.fixture.setUp()
        self.capability, self.transport, self.db = (self.fixture.capability,
                                                     self.fixture.transport, self.fixture.db)

    def tearDown(self):
        self.fixture.tearDown()

    def test_synthesis_keeps_excerpts_citations_and_source_limits(self):
        reply = self.capability.ask("最近AI有无更新？")
        self.assertEqual("items", reply.status)
        self.assertIn("综合模型不可用", reply.text)
        self.assertNotIn("为什么值得关注", reply.text)
        self.assertNotIn("原始候选", reply.text)
        self.assertNotIn("https://", reply.text)

    def test_github_read_uses_body_beyond_search_excerpt(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        body = "Release overview. " + "A" * 4400 + " Selected body detail."
        self.transport.replies[GITHUB] = json.dumps([{
            **release(), "body": body}]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        reply = self.capability.ask("最近AI有无更新？")
        self.assertIn("Selected body detail", reply.answer.items[0]["excerpt"])
        self.assertEqual("release_notes", reply.answer.items[0]["excerpt_kind"])
        self.assertEqual([GITHUB, BLOG], self.transport.calls)

    def test_approved_article_read_excludes_navigation(self):
        from tests.runtime.test_ai_research_capability import ARTICLE
        reply = self.capability.ask("最近AI有无更新？")
        article = next(item for item in reply.answer.read.result.data["items"]
                       if item["canonical_url"] == ARTICLE)
        self.assertEqual("article_body", article["excerpt_kind"])
        self.assertIn("intended use", article["excerpt"])
        self.assertNotIn("Site navigation", article["excerpt"])
        self.assertIn(ARTICLE, self.transport.calls)
        self.assertIn("综合模型不可用", reply.text)

    def test_unapproved_article_url_is_not_fetched(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB
        self.transport.replies[BLOG] = (
            "<rss><channel><item><title>Forged</title>"
            "<link>https://unapproved.example/article</link>"
            "<pubDate>Thu, 24 Sep 2026 01:00:00 GMT</pubDate>"
            "</item></channel></rss>").encode()
        reply = self.capability.ask("最近AI有无更新？")
        self.assertEqual("incomplete", reply.status)
        self.assertEqual([GITHUB, BLOG], self.transport.calls)
        self.assertNotIn("unapproved.example", reply.text)

    def test_article_failure_uses_feed_excerpt_as_partial_evidence(self):
        from tests.runtime.test_ai_research_capability import ARTICLE
        self.transport.replies[ARTICLE] = OSError("private transport detail")
        class Explainer:
            calls = 0
            def complete_research(self, data):
                self.calls += 1
                raise AssertionError("feed excerpt is too sparse for model guidance")
        model = Explainer()
        self.capability.synthesizer = model
        reply = self.capability.ask("最近AI有无更新？")
        self.assertEqual("incomplete", reply.status)
        article = next(item for item in reply.answer.read.result.data["items"]
                       if item["canonical_url"] == ARTICLE)
        self.assertEqual("feed_excerpt", article["excerpt_kind"])
        self.assertIn("检索或正文获取不完整", reply.text)
        self.assertIn("这次不推荐具体条目", reply.text)
        self.assertNotIn("private transport detail", reply.text)
        self.assertEqual(0, model.calls)
        self.assertIsNone(self.capability._recent_cache)

    def test_full_feed_content_avoids_unnecessary_article_request(self):
        import io
        import urllib.error
        from tests.runtime.test_ai_research_capability import ARTICLE, BLOG, GITHUB
        body = ("<p>The official feed describes a model update and its intended use. "
                "It explains the supported workflow and known limits. </p>" * 7)
        self.transport.replies[GITHUB] = OSError("unavailable")
        self.transport.replies[BLOG] = (
            '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
            '<item><title>Model announcement</title><link>' + ARTICLE + '</link>'
            '<pubDate>Thu, 24 Sep 2026 01:00:00 GMT</pubDate>'
            '<description>Short notice</description><content:encoded><![CDATA[' + body +
            ']]></content:encoded></item></channel></rss>').encode()
        self.transport.replies[ARTICLE] = urllib.error.HTTPError(
            ARTICLE, 403, "Forbidden", {}, io.BytesIO(b""))

        class Explainer:
            calls = 0

            def complete_research(self, data):
                self.calls += 1
                return json.dumps({"items": [{
                    "why": "这条官方说明提供了用途和限制的直接证据。",
                    "how": "按来源描述核对适用场景，不推断未列出的能力。",
                    "audience": "关注该模型用途的读者。"}]}, ensure_ascii=False)

        model = Explainer()
        self.capability.synthesizer = model
        reply = self.capability.ask("最近AI有什么更新？")
        self.assertEqual("incomplete", reply.status)
        self.assertEqual(1, model.calls)
        self.assertEqual("feed_full_content", reply.answer.items[0]["excerpt_kind"])
        self.assertEqual([], reply.answer.read.result.data["failures"])
        self.assertNotIn(ARTICLE, self.transport.calls)
        self.assertIn("为什么值得学：这条官方说明提供了用途和限制的直接证据", reply.text)
        self.assertIn(ARTICLE, reply.text)

    def test_bounded_article_extraction_marks_partial(self):
        from tests.runtime.test_ai_research_capability import ARTICLE
        self.transport.replies[ARTICLE] = (
            "<html><body><article>" + "Long article sentence. " * 2500 +
            "</article></body></html>").encode()
        reply = self.capability.ask("最近AI有无更新？")
        article = next(item for item in reply.answer.read.result.data["items"]
                       if item["canonical_url"] == ARTICLE)
        self.assertEqual("incomplete", reply.status)
        self.assertTrue(article["truncated"])
        self.assertLessEqual(len(article["excerpt"]), 24000)
        self.assertIn("检索或正文获取不完整", reply.text)
        self.assertNotIn("部分来源暂不可用", reply.text)

    def test_truncated_article_cannot_be_recommended_as_fully_read(self):
        from tests.runtime.test_ai_research_capability import ARTICLE, BLOG, GITHUB
        self.transport.replies[GITHUB] = b"[]"
        self.transport.replies[ARTICLE] = (
            "<html><article>" + "Substantial but incomplete source. " * 1000 +
            "</article></html>").encode()

        class Explainer:
            def complete_research(self, data):
                raise AssertionError("truncated content must not be recommended")

        self.capability.synthesizer = Explainer()
        reply = self.capability.ask("最近AI有什么值得学习？")
        self.assertEqual("incomplete", reply.status)
        self.assertTrue(reply.answer.read.result.data["items"][0]["truncated"])
        self.assertIn("这次不推荐具体条目", reply.text)
        self.assertEqual([GITHUB, BLOG, ARTICLE], self.transport.calls)

    def test_three_item_message_fits_wecom_and_keeps_citations(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        self.transport.replies[GITHUB] = json.dumps([{
            **release(i + 1, url=f"https://github.com/huggingface/transformers/releases/tag/v{i+1}"),
            "body": "The release adds a tokenizer option for multilingual text processing. "
                    "The notes describe how to enable it and state that defaults remain in place."
        } for i in range(3)]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        reply = self.capability.ask("最近AI有什么更新？")
        self.assertIn("这次不推荐具体条目", reply.text)
        self.assertNotIn("为什么值得关注", reply.text)
        self.assertLessEqual(len(reply.text.encode("utf-8")), 1900)

    def test_learning_explanation_and_sparse_evidence(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        self.transport.replies[GITHUB] = json.dumps([{
            **release(), "body": ("The release adds a tokenizer option for multilingual "
                                    "text processing. The notes describe how to enable it "
                                    "and state that existing defaults remain in place.")}]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        class Explainer:
            calls = 0
            def complete_research(self, data):
                self.calls += 1
                self.input = data
                return json.dumps({"items": [{
                    "why": "让多语言文本处理的使用者能识别一个新选项。",
                    "how": "可把它理解为可选能力，先核对启用条件。",
                    "audience": "处理多语言文本的开发者。",
                    "evidence": ["The release adds a tokenizer option for multilingual text processing."]}]},
                                  ensure_ascii=False)
        model = Explainer()
        self.capability.synthesizer = model
        with self.assertLogs("runtime.conversation.timing", level="INFO") as captured:
            rich = self.capability.ask("最近AI有无更新？")
        self.assertEqual(1, model.calls)
        attempts = [record for record in captured.records
                    if record.msg == "conversation.model_attempt"]
        self.assertEqual([("synthesis", "none")],
                         [(r.model_role, r.failure_category) for r in attempts])
        self.assertIn("为什么值得学：让多语言文本处理的使用者能识别一个新选项", rich.text)
        self.assertIn("tokenizer option", rich.text)
        self.assertIn("原文证据：The release adds a tokenizer option", rich.text)
        self.assertNotIn("The notes describe how to enable it", rich.text)
        self.capability._recent_cache = None
        self.transport.replies[GITHUB] = json.dumps([release()]).encode()
        sparse = self.capability.ask("最近AI有无更新？")
        self.assertEqual(1, model.calls)
        self.assertIn("这次不推荐具体条目", sparse.text)
        self.assertNotIn("暂不能判断其重要性", sparse.text)

    def test_frontier_question_selects_substantive_item_not_newest_marketing(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        marketing = {**release(11, published="2026-09-24T02:00:00Z",
                               url="https://github.com/huggingface/transformers/releases/tag/marketing"),
                     "name": "Customer spotlight", "body": "Customer marketing note. " * 20}
        research = {**release(12, published="2026-09-23T02:00:00Z",
                              url="https://github.com/huggingface/transformers/releases/tag/research"),
                    "name": "Research on inference optimization",
                    "body": "Measured inference optimization with reproducible benchmarks. " * 15}
        self.transport.replies[GITHUB] = json.dumps([marketing, research]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"

        class Selector:
            selected = None

            def complete_research_selection(self, data):
                self.selected = next(item["item_ref"] for item in data["items"]
                                     if "Research on inference" in item["title"])
                return json.dumps({"item_refs": [self.selected]})

            def complete_research(self, data):
                return json.dumps({"items": [{
                    "why": "可通过公开基准理解推理优化方法。",
                    "how": "先核对测量条件和适用范围。",
                    "audience": "研究推理系统的开发者。"}]}, ensure_ascii=False)

            def complete_research_overview(self, data):
                return json.dumps({"core": "值得学习可复现的推理优化证据。",
                                   "connection": "这只是一项来源，尚无独立核验。"}, ensure_ascii=False)

        selector = Selector()
        self.capability.synthesizer = selector
        self.capability.skill.selector = selector
        reply = self.capability.ask("帮我查一下最近有没有AI前沿资讯值得我了解学习")
        self.assertEqual(1, len(reply.answer.items))
        self.assertEqual("Research on inference optimization", reply.answer.items[0]["title"])
        self.assertIn("为什么值得学：可通过公开基准理解推理优化方法", reply.text)
        self.assertNotIn("Customer spotlight", reply.text)
        self.assertNotIn("来源内容过少", reply.text)

    def test_sparse_item_does_not_block_rich_item_overview(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        self.transport.replies[GITHUB] = json.dumps([{
            **release(), "body": "Detailed technical release evidence. " * 20}]).encode()
        from tests.runtime.test_ai_research_capability import ARTICLE
        self.transport.replies[ARTICLE] = OSError("article unavailable")

        class Synthesizer:
            def complete_research(self, data):
                return json.dumps({"items": [{"why": "这项技术变化值得核对。",
                                             "how": "对照原文验证具体限制。",
                                             "audience": "相关开发者。"}]}, ensure_ascii=False)

            def complete_research_overview(self, data):
                return json.dumps({"core": "应先学习可核对的技术变化。",
                                   "connection": "当前证据仅来自一个项目。"}, ensure_ascii=False)

        self.capability.synthesizer = Synthesizer()
        reply = self.capability.ask("最近AI前沿有什么值得学？")
        self.assertIn("核心判断（助手归纳）", reply.text)
        self.assertIn("为什么值得学", reply.text)
        self.assertNotIn("适合谁关注", reply.text)

    def test_generic_model_guidance_is_not_delivered_as_learning_value(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        self.transport.replies[GITHUB] = json.dumps([{
            **release(), "body": "Detailed release evidence. " * 20}]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"

        class GenericModel:
            def complete_research(self, data):
                return json.dumps({"items": [{
                    "why": "这条版本发布提供了追踪该主题变化的原始记录。",
                    "how": "先阅读原文再判断实际影响。",
                    "audience": "关注这一主题的读者。"}]}, ensure_ascii=False)

        self.capability.synthesizer = GenericModel()
        reply = self.capability.ask("最近AI前沿有什么值得了解学习？")
        self.assertIn("这次不推荐具体条目", reply.text)
        self.assertNotIn("提供了追踪该主题变化的原始记录", reply.text)
        from runtime.ai_research.integration import AIResearchBriefingGateway
        notice = AIResearchBriefingGateway._notification_summary(
            reply, "2026-09-24 AI 研究简报", 1900)
        self.assertIn("综合模型未生成可核验的推荐理由", notice)
        self.assertNotIn("原始来源和日期", notice)
        self.assertNotIn("https://", notice)

    def test_unverifiable_model_quote_is_not_delivered(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        self.transport.replies[GITHUB] = json.dumps([{
            **release(), "body": "Measured inference result with stated limits. " * 12}]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"

        class UnverifiableModel:
            def complete_research(self, data):
                return json.dumps({"items": [{
                    "why": "展示了可复现的推理结果。",
                    "how": "核对测量条件和限制。",
                    "audience": "推理系统开发者。",
                    "evidence": ["A breakthrough not stated in the release."]}]},
                    ensure_ascii=False)

        self.capability.synthesizer = UnverifiableModel()
        reply = self.capability.ask("最近AI前沿有什么值得学习？")
        self.assertIn("这次不推荐具体条目", reply.text)
        self.assertNotIn("A breakthrough", reply.text)

    def test_research_reads_late_evidence_before_cross_item_overview(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        self.transport.replies[GITHUB] = json.dumps([
            {**release(index, url=f"https://github.com/huggingface/transformers/releases/tag/v{index}"),
             "body": "Release context. " * 140 + f"Late finding {index}."}
            for index in (1, 2)]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"

        class Reader:
            def __init__(self):
                self.contents = []
                self.overview_input = None

            def complete_research(self, data):
                content = data["items"][0]["content"]
                self.contents.append(content)
                assert "Late finding" in content
                return json.dumps({"items": [{
                    "why": "这篇发布说明包含结尾处的重要更新。",
                    "how": "结合完整说明理解更新，不把不同版本当作相互验证。",
                    "audience": "关注该项目发布的开发者。"}]}, ensure_ascii=False)

            def complete_research_overview(self, data):
                self.overview_input = data
                return json.dumps({"core": "两项发布都需要结合原始说明判断。",
                                   "connection": "它们属于同一项目，但不是彼此的独立证据。"},
                                  ensure_ascii=False)

        reader = Reader()
        self.capability.synthesizer = reader
        reply = self.capability.ask("最近AI有什么更新？")
        self.assertEqual(2, len(reader.contents))
        self.assertEqual(2, len(reader.overview_input["items"]))
        self.assertIn("核心判断（助手归纳）", reply.text)
        self.assertIn("非独立核验", reply.text)
        self.assertEqual(2, reply.text.count("https://github.com/huggingface/transformers/releases/tag/"))
        self.assertLessEqual(len(reply.text.encode("utf-8")), 1900)
        from runtime.ai_research.integration import AIResearchBriefingGateway
        notice = AIResearchBriefingGateway._notification_summary(
            reply, "2026-09-24 AI 研究简报", 1900)
        self.assertIn("核心判断（助手归纳）", notice)
        self.assertIn("https://github.com/huggingface/transformers/releases/tag/", notice)
        self.assertLessEqual(len(notice.encode("utf-8")), 2048)

        self.capability._recent_cache = None
        reader.complete_research_overview = lambda data: json.dumps({
            "core": "不存在的 999 项成果已经验证。", "connection": "两篇来源可互相证明。"},
            ensure_ascii=False)
        rejected = self.capability.ask("最近AI有什么更新？")
        self.assertNotIn("999", rejected.text)
        self.assertNotIn("核心判断（助手归纳）", rejected.text)

    def test_long_release_reads_each_section_and_preserves_late_evidence(self):
        from tests.runtime.test_ai_research_capability import BLOG, GITHUB, release
        late = "Late evidence confirms an optional workflow."
        self.transport.replies[GITHUB] = json.dumps([{
            **release(), "body": "Neutral release context. " * 700 + late}]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"

        class LongReader:
            def __init__(self):
                self.chunks = []
                self.combined = None

            def complete_research_chunk(self, data):
                content = data["content"]
                self.chunks.append(content)
                quote = late if late in content else content[:40]
                return json.dumps({"evidence": [quote, content[:324]],
                                   "reading": "这段提供了原始依据，不能扩大结论。"},
                                  ensure_ascii=False)

            def complete_research(self, data):
                self.combined = data["items"][0]["content"]
                return json.dumps({"items": [{
                    "why": "发布说明的末段也包含值得核对的信息。",
                    "how": "应结合各段证据理解，不只看开头。",
                    "audience": "关注该项目发布的开发者。"}]}, ensure_ascii=False)

            def complete_research_overview(self, data):
                return json.dumps({"core": "这项发布需要结合全文理解。",
                                   "connection": "只有一项来源，不能推断独立核验。"},
                                  ensure_ascii=False)

        reader = LongReader()
        self.capability.synthesizer = reader
        reply = self.capability.ask("最近AI有什么更新？")
        self.assertGreater(len(reader.chunks), 1)
        self.assertIn(late, reader.chunks[-1])
        self.assertIn(late, reader.combined)
        self.assertIn("核心判断（助手归纳）", reply.text)
        self.assertFalse(reply.answer.read.result.data["items"][0]["truncated"])
        self.assertIn("原文证据：", reply.text)

        self.capability._recent_cache = None
        reader.complete_research_chunk = lambda data: json.dumps({
            "evidence": ["A quote not present in the article."], "reading": "无依据的判断。"},
            ensure_ascii=False)
        rejected = self.capability.ask("最近AI有什么更新？")
        self.assertNotIn("无依据的判断", rejected.text)
        self.assertNotIn("核心判断（助手归纳）", rejected.text)

    def test_recent_cache_hit_explicit_refresh_and_grant_check(self):
        from tests.runtime.test_ai_research_capability import ARTICLE, BLOG, GITHUB
        first = self.capability.ask("最近AI有无更新？")
        self.assertEqual("items", first.status)
        self.assertEqual([GITHUB, BLOG, ARTICLE], self.transport.calls)
        second = self.capability.ask("最近AI有无更新？")
        self.assertIs(first, second)
        self.assertEqual(3, len(self.transport.calls))
        self.capability.ask("刷新最近AI更新")
        self.assertEqual(6, len(self.transport.calls))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        denied = self.capability.ask("最近AI有无更新？")
        self.assertEqual("authorization_required", denied.status)
        self.assertEqual(6, len(self.transport.calls))

    def test_partial_results_are_not_cached_or_overstated(self):
        from tests.runtime.test_ai_research_capability import GITHUB
        self.transport.replies[GITHUB] = OSError("unavailable")
        first = self.capability.ask("最近AI有无更新？")
        self.assertEqual("incomplete", first.status)
        self.assertIn("检索或正文获取不完整", first.text)
        self.assertIn("这次不推荐具体条目", first.text)
        self.capability.ask("最近AI有无更新？")
        self.assertEqual(6, len(self.transport.calls))


if __name__ == "__main__":
    unittest.main()
