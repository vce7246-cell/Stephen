"""Fixed-source research user and scheduled workflow tests; no live network."""

import io
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from runtime.__main__ import tick
from runtime.ai_research import AIResearchBriefingGateway, AIResearchCapability, ResearchConnection
from runtime.ai_research.skill import ResearchContext
from runtime.ai_research.sources import (GitHubRateLimited, PublicSourceHTTPTransport,
                                         SourceCatalog)
from runtime.ai_research.sources import OfficialBlogAdapter
from runtime.credentials.contracts import CredentialMetadataV1, CredentialRejected
from runtime.credentials.github_public import (
    BrokerAuthorizedGitHubRead, GitHubPublicReadBroker, GITHUB_ACCOUNT, GITHUB_BINDING,
    GITHUB_CLIENT_BINDING, GITHUB_SCOPE,)
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.core.contracts_v1 import ToolCallV1
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository


NOW = datetime(2026, 9, 24, 4, tzinfo=timezone.utc)
GITHUB = "https://api.github.com/repos/huggingface/transformers/releases?per_page=50&page=1"
BLOG = "https://openai.com/news/rss.xml"
ARTICLE = "https://openai.com/index/model-announcement/"
HF_FEED = "https://huggingface.co/blog/feed.xml"
PYTORCH_FEED = "https://pytorch.org/blog/feed/"


def release(release_id=10, *, published="2026-09-24T01:00:00Z", url=None):
    return {"id": release_id, "name": "Library update", "tag_name": "v1",
            "published_at": published,
            "html_url": url or "https://github.com/huggingface/transformers/releases/tag/v1",
            "body": "Official release notes", "draft": False}


def feed(date="Thu, 24 Sep 2026 01:00:00 GMT"):
    return ("<rss><channel><item><title>Model announcement</title>"
            "<link>https://openai.com/index/model-announcement/</link>"
            f"<pubDate>{date}</pubDate><description>Official blog note</description>"
            "</item></channel></rss>").encode()


class FixtureTransport:
    def __init__(self):
        self.replies = {
            GITHUB: json.dumps([release(), release()]).encode(), BLOG: feed(),
            ARTICLE: ("<html><body><nav>Site navigation</nav><article>"
                      "<h1>Model announcement</h1><p>The official article describes "
                      "a model update and gives examples of its intended use. "
                      "Readers should check the article for scope and limitations.</p>"
                      "</article></body></html>").encode()}
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        value = self.replies[url]
        if isinstance(value, Exception):
            raise value
        return value


class AIResearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.sqlite3")
        init_db(self.db)
        self.repo = Repository(self.db)
        self.transport = FixtureTransport()
        self.connection = ResearchConnection("user", "grant", "Asia/Shanghai")
        self._grant_and_schedule()
        self.capability = AIResearchCapability(self.repo, self.connection, self.transport,
                                               clock=lambda: NOW)

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _grant_and_schedule(self):
        stamp = NOW.isoformat(timespec="seconds")
        self.db.execute(
            """INSERT INTO automation_grants
               (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("grant", "daily-ai-research-briefing", "user",
             json.dumps({"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                         "source_catalog_version": "1",
                         "sources": ["github-transformers", "blog-openai"]}),
             json.dumps({"version": 1, "channels": ["mock"]}), "Asia/Shanghai",
             (NOW - timedelta(days=1)).isoformat(timespec="seconds"),
             (NOW + timedelta(days=30)).isoformat(timespec="seconds"), stamp, stamp, stamp))
        self.db.execute(
            """INSERT INTO schedules
               (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,timezone,
                enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
               VALUES ('research-schedule','daily-ai-research-briefing','1','grant',
                       'daily@08:00','Asia/Shanghai',1,?,'run-once','forbid-overlap',?,?)""",
            ((NOW - timedelta(minutes=1)).isoformat(timespec="seconds"), stamp, stamp))

    def test_observed_source_identity_survives_provider_restart_and_respects_grant(self):
        reply = self.capability.ask("今天AI领域有什么更新")
        ref = reply.answer.search.result.provenance[0]
        source = self.capability.locate_source(ref)
        self.assertEqual("user", source["user_ref"])
        self.assertEqual("grant", source["grant_ref"])
        self.assertTrue(source["stable_id"])
        self.assertTrue(source["canonical_url"].startswith("https://"))
        restarted = AIResearchCapability(self.repo, self.connection, self.transport,
                                         clock=lambda: NOW)
        self.assertEqual({}, restarted.provider.snapshots)
        self.assertEqual(source["stable_id"], restarted.locate_source(ref)["stable_id"])
        self.assertEqual("available", restarted.recheck_source(ref))
        self.assertIsNone(restarted.source_refs.get("other-user", ref))
        self.assertIsNone(restarted.locate_source("unknown"))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        self.assertIsNone(restarted.locate_source(ref))
        self.assertEqual("authorization_required", restarted.recheck_source(ref))

    def test_run_coverage_survives_reopen_and_matches_delivered_section(self):
        from runtime.workflows.personal_briefing import PersonalBriefingGateway, SECTIONS
        gateway = PersonalBriefingGateway(user_ref="user", workflow_grant_id="brief",
                                          ai_research=self.capability)
        self.capability.ask("最近AI有什么更新？")  # warm the interactive cache
        self.transport.replies[GITHUB] = json.dumps([
            {**release(i), "body": "x" * (25000 if i == 2 else 80 if i == 1 else 79)}
            for i in range(1, 30)]).encode()
        self.transport.replies[ARTICLE] = TimeoutError()
        section, _ = gateway._read(SimpleNamespace(invocation_id="inv", workflow_run_id="audit"),
                                   *SECTIONS[2])
        text = gateway._synthesize(dict(calendar="无", email="无", research=section))
        with closing(sqlite3.connect(Path(self.temp.name, "state.sqlite3").as_uri() + "?mode=ro",
                                     uri=True)) as audit:
            counts = audit.execute("""SELECT discovered, read_count, reliable FROM
                ai_research_run_coverage WHERE workflow_run_id='audit'""").fetchall()
            self.assertEqual([(30, 24, 1)], counts)
            self.assertIn("本次发现 %d 条，已逐篇读取 %d 条，其中可靠正文 %d 条。" % counts[0], text)
            details = audit.execute("""SELECT excerpt_kind, char_count, truncated, reliable,
                reason, fetch_error FROM ai_research_read_items""").fetchall()
            self.assertIn(("release_notes", 80, 0, 1, None, None), details)
            self.assertIn(("release_notes", 79, 0, 0, "too_short", None), details)
            self.assertIn(("release_notes", 24000, 1, 0, "truncated", None), details)
            self.assertTrue(any(row[-2:] == ("excerpt_only", "timeout") for row in details))
            for kind, length, truncated, reliable, _, _ in details:
                qualifies = not truncated and (
                    kind in ("article_body", "release_notes") and length >= 80
                    or kind == "feed_full_content" and length >= 500)
                self.assertEqual(qualifies, bool(reliable))
            self.assertEqual(6, audit.execute("""SELECT COUNT(*) FROM ai_research_source_refs s
                JOIN ai_research_run_searches a USING(search_call_ref)
                LEFT JOIN ai_research_read_items i USING(provenance_ref)
                WHERE a.workflow_run_id='audit' AND i.provenance_ref IS NULL""").fetchone()[0])

    def test_empty_failed_and_historical_runs_are_distinct(self):
        self.transport.replies[GITHUB] = b"[]"
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        self.capability.ask("最近AI有什么更新？", workflow_run_id="empty")
        self.transport.replies[GITHUB] = self.transport.replies[BLOG] = TimeoutError()
        self.capability.ask("最近AI有什么更新？", workflow_run_id="failed")
        rows = self.db.execute("""SELECT workflow_run_id, status, discovered, read_count, reliable
            FROM ai_research_run_coverage ORDER BY workflow_run_id""").fetchall()
        self.assertEqual([("empty", "empty", 0, 0, 0), ("failed", "error", 0, 0, 0)],
                         list(map(tuple, rows)))

    def test_recheck_cannot_treat_missing_or_unavailable_source_as_invalid(self):
        reply = self.capability.ask("今天AI领域有什么更新")
        refs = [row for row in self.db.execute(
            "SELECT provenance_ref,source_id FROM ai_research_source_refs")]
        blog_ref = next(row["provenance_ref"] for row in refs
                        if row["source_id"] == "blog-openai")
        self.transport.replies[ARTICLE] = urllib.error.HTTPError(
            ARTICLE, 503, "unavailable", {}, None)
        self.assertEqual("indeterminate", self.capability.recheck_source(blog_ref))
        self.transport.replies[BLOG] = b"<rss><channel></channel></rss>"
        self.assertEqual("indeterminate", self.capability.recheck_source(blog_ref))

        self.transport.replies[BLOG] = feed()
        github_ref = next(row["provenance_ref"] for row in refs
                          if row["source_id"] == "github-transformers")
        self.transport.replies[GITHUB] = json.dumps([release(11)]).encode()
        self.assertEqual("indeterminate", self.capability.recheck_source(github_ref))

    def test_search_intent_mapping_dedup_and_citations(self):
        reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("items", reply.status)
        self.assertEqual(2, len(reply.answer.read.result.data["items"]))
        self.assertIn("综合模型不可用", reply.text)
        self.assertNotIn("github.com/huggingface/transformers/releases", reply.text)
        self.assertTrue(any("github.com/huggingface/transformers/releases" in item["canonical_url"]
                            for item in reply.answer.read.result.data["items"]))
        self.assertIn("指定来源", reply.text)
        self.assertEqual("ai-research-search-result-v1", reply.answer.search.result.data["schema"])
        self.assertEqual("ai-research-read-result-v1", reply.answer.read.result.data["schema"])
        self.assertEqual([GITHUB, BLOG, ARTICLE], self.transport.calls)
        self.assertEqual("internal", self.capability.skill.build_search_call(
            "最近AI有什么新闻", NOW - timedelta(days=7), NOW, "Asia/Shanghai",
            ResearchContext(
                "user", "grant", "run", "agent", "step"), "call").data_classification)

    def test_recent_intent_and_empty(self):
        self.transport.replies[GITHUB] = b"[]"
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        reply = self.capability.ask("最近AI有什么新闻")
        self.assertEqual("empty", reply.status)
        self.assertIn("指定来源", reply.text)
        self.assertIn("不代表整个 AI 领域", reply.text)
        self.assertIsNone(reply.answer.read)

    def test_feed_history_beyond_limit_does_not_make_window_partial(self):
        recent = "Thu, 24 Sep 2026 01:00:00 GMT"
        old = "Wed, 01 Jan 2025 01:00:00 GMT"
        def item(index, date):
            return (f"<item><title>Update {index}</title>"
                    f"<link>https://openai.com/index/update-{index}/</link>"
                    f"<pubDate>{date}</pubDate><description>Note</description></item>")
        self.transport.replies[BLOG] = (
            "<rss><channel>" + item(0, recent) +
            "".join(item(i, old) for i in range(1, 101)) +
            "</channel></rss>").encode()
        source = SourceCatalog().sources[1]
        found, complete = OfficialBlogAdapter().search(
            source, NOW - timedelta(days=7), NOW + timedelta(days=1), self.transport)
        self.assertTrue(complete)
        self.assertEqual(1, len(found))

        self.transport.replies[BLOG] = (
            "<rss><channel>" +
            "".join(item(i, recent) for i in range(101)) +
            "</channel></rss>").encode()
        found, complete = OfficialBlogAdapter().search(
            source, NOW - timedelta(days=7), NOW + timedelta(days=1), self.transport)
        self.assertFalse(complete)
        self.assertEqual(100, len(found))

    def test_pytorch_short_feed_does_not_claim_full_window(self):
        def feed_with_count(count):
            return ("<rss><channel>" + "".join(
                f"<item><title>Update {index}</title>"
                f"<link>https://pytorch.org/blog/update-{index}/</link>"
                "<pubDate>Thu, 24 Sep 2026 01:00:00 GMT</pubDate>"
                "<description>Research update</description></item>"
                for index in range(count)) + "</channel></rss>").encode()

        source = SourceCatalog("2").sources[2]
        self.transport.replies[PYTORCH_FEED] = feed_with_count(9)
        found, complete = OfficialBlogAdapter().search(
            source, NOW - timedelta(days=7), NOW + timedelta(days=1), self.transport)
        self.assertEqual(9, len(found))
        self.assertTrue(complete)

        self.transport.replies[PYTORCH_FEED] = feed_with_count(10)
        found, complete = OfficialBlogAdapter().search(
            source, NOW - timedelta(days=7), NOW + timedelta(days=1), self.transport)
        self.assertEqual(10, len(found))
        self.assertFalse(complete)

        scope = {"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                 "source_catalog_version": "2",
                 "sources": ["github-transformers", "blog-huggingface", "blog-pytorch"]}
        self.db.execute("UPDATE automation_grants SET scope_json=? WHERE grant_id='grant'",
                        (json.dumps(scope),))
        self.transport.replies[GITHUB] = b"[]"
        self.transport.replies[HF_FEED] = b"<rss><channel/></rss>"
        for index in range(10):
            self.transport.replies[f"https://pytorch.org/blog/update-{index}/"] = (
                b"<html><article><p>Research update and measured limitations. "
                b"The article describes an experiment, its methods, the evidence, "
                b"and the scope in which the result applies.</p>"
                b"</article></html>")
        capability = AIResearchCapability(self.repo, self.connection, self.transport,
                                          clock=lambda: NOW)
        reply = capability.ask("最近AI有什么更新？")
        self.assertEqual("incomplete", reply.status)
        self.assertEqual("feed_window_limit", next(
            source["error_reason"] for source in reply.source_health
            if source["source_id"] == "blog-pytorch"))
        self.assertEqual("partial", next(
            source["status"] for source in reply.answer.coverage
            if source["source_id"] == "blog-pytorch"))
        message = AIResearchCapability._message(
            reply.answer, "最近 7 天（指定来源）", reply.source_health,
            ({"why": "A measured research result", "how": "Check the stated scope"},))
        self.assertIn("订阅源窗口可能未覆盖全部文章", message)

    def test_feed_full_content_is_sanitized_and_bounded(self):
        self.transport.replies[BLOG] = (
            '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/">'
            '<channel><item><title>Update</title>'
            '<link>https://openai.com/index/update/</link>'
            '<pubDate>Thu, 24 Sep 2026 01:00:00 GMT</pubDate>'
            '<description>Short excerpt</description>'
            '<content:encoded><![CDATA[<article><script>private-marker</script><p>'
            + 'Evidence ' * 4000 + '</p></article>]]></content:encoded>'
            '</item></channel></rss>').encode()
        found, complete = OfficialBlogAdapter().search(
            SourceCatalog().sources[1], NOW - timedelta(days=7),
            NOW + timedelta(days=1), self.transport)
        self.assertTrue(complete)
        self.assertEqual('feed_full_content', found[0].excerpt_kind)
        self.assertNotIn('private-marker', found[0].content)
        self.assertEqual(24000, len(found[0].content))
        self.assertTrue(found[0].content_truncated)

    def test_read_selection_includes_distinct_source_before_more_releases(self):
        self.transport.replies[GITHUB] = json.dumps([
            release(index, published=f"2026-09-{24 - index:02d}T01:00:00Z",
                    url=f"https://github.com/huggingface/transformers/releases/tag/v{index}")
            for index in (1, 2, 3)]).encode()
        self.transport.replies[BLOG] = feed("Wed, 23 Sep 2026 01:00:00 GMT")
        reply = self.capability.ask("最近AI有什么更新？")
        self.assertEqual(["github-transformers", "blog-openai", "github-transformers"],
                         [item["source_id"] for item in reply.answer.read.result.data["items"][:3]])
        self.assertIn("已逐篇读取 4 条", reply.text)

    def test_research_reads_each_discovered_item_and_marks_reliability(self):
        self.transport.replies[GITHUB] = json.dumps([
            {**release(index, published=f"2026-09-23T{index:02d}:00:00Z"),
             "body": "Measured research evidence with stated limits. " * 4}
            for index in range(1, 13)]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        reply = self.capability.ask("最近AI有什么更新？")
        self.assertEqual(12, len(reply.answer.read.result.data["items"]))
        self.assertEqual(12, len(reply.answer.reliability))
        self.assertTrue(all(item["reliable"] for item in reply.answer.reliability))
        self.assertIn("已逐篇读取 12 条", reply.text)
        self.assertNotIn("未逐篇阅读其余条目", reply.text)

    def test_short_body_is_excluded_from_reliable_recommendation(self):
        short = {**release(99), "body": "Short note"}
        rich = {**release(100), "body": "Measured inference result with limits. " * 8}
        self.transport.replies[GITHUB] = json.dumps([short, rich]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        reply = self.capability.ask("最近AI有什么更新？")
        reasons = {item["item_ref"]: item for item in reply.answer.reliability}
        self.assertEqual("too_short", reasons[reply.answer.read.result.data["items"][0]["item_ref"]]["reason"])
        self.assertIn("可靠正文 1 条", reply.text)

    def test_read_cap_reports_unread_items_instead_of_claiming_full_coverage(self):
        self.transport.replies[GITHUB] = json.dumps([
            {**release(index, published=f"2026-09-23T{index % 24:02d}:00:00Z"),
             "body": "Measured research evidence with stated limits. " * 4}
            for index in range(1, 31)]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        reply = self.capability.ask("最近AI有什么更新？")
        self.assertEqual(24, len(reply.answer.read.result.data["items"]))
        self.assertFalse(reply.answer.complete)
        self.assertEqual("incomplete", reply.status)
        self.assertIn("未逐篇读取其余条目", reply.text)

    def test_selection_fallback_reaches_late_reliable_body(self):
        rows = [release(i) for i in range(1, 5)]
        rows[-1].update(name="Late evidence", body="Measured outcome with stated limitations. " * 4)
        self.transport.replies[GITHUB] = json.dumps(rows).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        for selector in (None, SimpleNamespace(complete_research_selection=lambda _: "{}")):
            self.capability.skill.selector = selector
            reply = self.capability.ask("今天AI有什么更新？")
            self.assertEqual(["Late evidence"], [item["title"] for item in reply.answer.items])

    def test_reliable_body_without_synthesis_model_has_specific_reason(self):
        reply = self.capability.ask("今天AI有什么更新？")
        self.assertIn("综合模型不可用", reply.text)
        self.assertIn("可靠正文 1 条", reply.text)

    def test_long_three_item_reply_keeps_all_reviewed_sources(self):
        urls = (
            "https://huggingface.co/blog/LiquidAI/open-d1",
            "https://pytorch.org/blog/research-update/",
            "https://github.com/huggingface/transformers/releases/tag/v5.19.0",
        )
        items = tuple({"title": f"Research article {index} " + "extended title " * 8,
                       "source_id": source, "published_at": "2026-10-07T00:00:00Z",
                       "canonical_url": url}
                      for index, (source, url) in enumerate(zip(
                          ("blog-huggingface", "blog-pytorch", "github-transformers"),
                          urls), 1))
        explanations = tuple({"why": "这一设计值得学习，因为它展示了任务结构与计算安排的关系。" * 5,
                              "how": "结合原文的限制理解具体适用场景。" * 6,
                              "evidence": ["The measured evidence has stated limits. " * 7]}
                             for _ in items)
        answer = SimpleNamespace(
            status="incomplete", items=items,
            search=SimpleNamespace(result=SimpleNamespace(data={"items": [{}] * 11})),
            coverage=({"source_id": "blog-pytorch", "status": "partial",
                       "reason_code": "feed_window_limit"},))
        text = AIResearchCapability._message(
            answer, "最近 7 天（指定来源）", (), explanations,
            {"core": "三篇文章分别讨论模型判断、论证改进与推理调度。" * 4,
             "connection": "它们处于不同层次，并非相互验证。" * 5})
        for index, url in enumerate(urls, 1):
            self.assertIn(f"[{index}]", text)
            self.assertIn(url, text)
        self.assertIn("原文证据：", text)
        self.assertIn("未逐篇阅读其余条目", text)
        self.assertTrue("检索说明：" in text or "检索覆盖不完整" in text)
        self.assertNotIn("仅展示 1 条", text)
        self.assertLessEqual(len(text.encode("utf-8")), 1900)

        explanations = ({**explanations[0],
                         "how": "先理解会话如何关联请求。文中未报告联合效果。" * 8},
                        explanations[1], {})
        text = AIResearchCapability._message(
            answer, "最近 7 天（指定来源）", (), explanations,
            {"core": "两篇文章分别讨论模型判断与推理调度。" * 5,
             "connection": "这不是来源之间的相互验证。" * 5})
        self.assertIn(urls[0], text)
        self.assertIn(urls[1], text)
        self.assertNotIn(urls[2], text)
        self.assertIn("读取原文 3 条", text)
        self.assertNotIn("深入阅读 3 条", text)
        self.assertIn("已读 3 条中，2 条形成推荐", text)
        self.assertTrue(next(line for line in text.splitlines()
                             if line.startswith("怎么理解：")).endswith("。"))
        self.assertLessEqual(len(text.encode("utf-8")), 1900)

    def test_compact_reply_keeps_complete_takeaway_and_links(self):
        titles = (
            "Multimodal open d1 decision models for the edge",
            "Session-Aware Agentic Inference with NVIDIA Dynamo",
            "One Model Family, Two Gold-Level Results: Fine-Tuning and Test-Time Reasoning",
        )
        urls = (
            "https://huggingface.co/blog/LiquidAI/open-d1",
            "https://pytorch.org/blog/session-aware-agentic-inference-with-nvidia-dynamo/",
            "https://huggingface.co/blog/nvidia/nemotron-ioi-and-imo-2026",
        )
        items = tuple({"title": title, "source_id": source,
                       "published_at": "2026-10-07T00:00:00Z", "canonical_url": url}
                      for title, source, url in zip(titles, (
                          "blog-huggingface", "blog-pytorch", "blog-huggingface"), urls))
        explanations = tuple({
            "why": "值得学习的是按任务结构安排计算。额外分析说明具体的边界与限制。",
            "how": "先理解问题如何设定判断标准。不要把材料没有验证的效果当作结论。",
            "evidence": ["decision models don't produce tokens but answer in a single forward pass; "
                         "additional evidence without a sentence boundary"],
        } for _ in items)
        core = ("三篇笔记展示按任务组织模型工作的不同方式：一次前向计算回答结构化问题；"
                "按会话关联推理请求；在解题过程中使用反馈改进论证。")
        connection = ("它们分别关注单次调用、跨请求调度和解题过程，提供了不同层级的设计视角。"
                      "竞赛结果不能直接证明其他两个方法的效果。")
        answer = SimpleNamespace(
            status="complete", items=items,
            search=SimpleNamespace(result=SimpleNamespace(data={"items": [{}] * 11})),
            coverage=())
        text = AIResearchCapability._message(
            answer, "最近 7 天（指定来源）", (), explanations,
            {"core": core, "connection": connection})
        self.assertIn("核心判断（助手归纳）：" + core, text)
        if "综合理解（非独立核验）：" in text:
            self.assertIn("综合理解（非独立核验）：" + connection, text)
        for title, url in zip(titles, urls):
            self.assertIn(title, text)
            self.assertIn(url, text)
        self.assertNotIn("…", text)
        self.assertFalse(any(line.endswith("；") for line in text.splitlines()))
        self.assertLessEqual(len(text.encode("utf-8")), 1900)

    def test_v2_catalog_adds_public_sources_only_with_matching_grant(self):
        scope = {"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                 "source_catalog_version": "2",
                 "sources": ["github-transformers", "blog-huggingface", "blog-pytorch"]}
        self.db.execute("UPDATE automation_grants SET scope_json=? WHERE grant_id='grant'",
                        (json.dumps(scope),))
        self.assertFalse(self.capability.grants.active())
        self.transport.replies[HF_FEED] = (
            "<rss><channel><item><title>AI research update</title>"
            "<link>https://huggingface.co/blog/research-update</link>"
            "<pubDate>Thu, 24 Sep 2026 01:00:00 GMT</pubDate>"
            "<description>Official research note</description></item></channel></rss>").encode()
        self.transport.replies["https://huggingface.co/blog/research-update"] = (
            "<html><article><p>Detailed public research note with a bounded source. "
            "It describes evidence and limitations.</p></article></html>").encode()
        self.transport.replies[PYTORCH_FEED] = (
            "<rss><channel><item><title>Inference research update</title>"
            "<link>https://pytorch.org/blog/inference-update/</link>"
            "<pubDate>Thu, 24 Sep 2026 01:00:00 GMT</pubDate>"
            "<description>Official engineering note</description></item></channel></rss>").encode()
        self.transport.replies["https://pytorch.org/blog/inference-update/"] = (
            "<html><article><p>Inference engineering details and measured limits. "
            "This note describes an approved source.</p></article></html>").encode()
        capability = AIResearchCapability(self.repo, self.connection, self.transport,
                                          clock=lambda: NOW)
        self.assertTrue(capability.grants.active())
        reply = capability.ask("最近AI有什么更新？")
        self.assertEqual({"github-transformers", "blog-huggingface", "blog-pytorch"},
                         {item["source_id"] for item in reply.answer.read.result.data["items"]})
        self.assertNotIn(BLOG, self.transport.calls)

    def test_partial_failure_cannot_mean_no_updates(self):
        self.transport.replies[GITHUB] = OSError("private raw failure")
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("incomplete", reply.status)
        self.assertIn("检索或正文获取不完整", reply.text)
        self.assertNotIn("未找到更新", reply.text)
        self.assertNotIn("private raw failure", json.dumps(reply.answer.search.result.to_dict()))
        self.transport.replies[BLOG] = OSError("another private failure")
        self.assertEqual("error", self.capability.ask("今天AI领域有什么更新").status)

    def test_invalid_source_and_unapproved_url(self):
        catalog = SourceCatalog()
        with self.assertRaises(ValueError):
            catalog.select(("arxiv",))
        transport = PublicSourceHTTPTransport(catalog)
        with self.assertRaises(ValueError):
            transport.get("https://example.com/?q=user")
        self.transport.replies[GITHUB] = json.dumps([release(
            url="https://evil.example/steal")]).encode()
        reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("incomplete", reply.status)
        self.assertNotIn("evil.example", reply.text)

    def test_public_source_transport_keeps_bounded_feed_download(self):
        transport = PublicSourceHTTPTransport(SourceCatalog())
        class Opener:
            def __init__(self, payload):
                self.payload = payload

            def open(self, request, timeout):
                return io.BytesIO(self.payload)

        transport._opener = Opener(b"x" * 750_000)
        self.assertEqual(750_000, len(transport.get(BLOG)))
        transport._opener = Opener(b"x" * 1_000_001)
        with self.assertRaisesRegex(ValueError, "source response too large"):
            transport.get(BLOG)
        transport._opener = Opener(b"<article>approved text</article>")
        with self.assertRaises(ValueError):
            transport.get(ARTICLE)
        with self.assertRaises(ValueError):
            transport.get_article("forged-search", ARTICLE)
        transport.approve_articles("search-1", (ARTICLE,))
        self.assertIn(b"approved text", transport.get_article("search-1", ARTICLE))
        with self.assertRaises(ValueError):
            transport.get_article("search-1", "https://unapproved.example/article")
        with self.assertRaises(ValueError):
            transport.get_article("search-1", ARTICLE + "?next=https://unapproved.example")

    def test_v2_article_approval_checks_each_blog_independently(self):
        transport = PublicSourceHTTPTransport(SourceCatalog("2"))
        huggingface = "https://huggingface.co/blog/research-update"
        pytorch = "https://pytorch.org/blog/inference-update/"
        transport.approve_articles("search-v2", (huggingface, pytorch))
        self.assertEqual({huggingface, pytorch},
                         set(transport._articles["search-v2"][1]))
        with self.assertRaises(ValueError):
            transport.approve_articles("search-forged", ("https://unapproved.example/article",))

    def test_optional_github_auth_only_attaches_to_approved_release_endpoint(self):
        class Auth:
            calls = 0

            def bearer(self):
                self.calls += 1
                return "Bearer fixture-token"

        class Opener:
            requests = []

            def open(self, request, timeout):
                self.requests.append(request)
                response = io.BytesIO(b"[]")
                response.headers = {}
                return response

        auth, opener = Auth(), Opener()
        transport = PublicSourceHTTPTransport(SourceCatalog(), github_auth=auth)
        transport._opener = opener
        self.assertEqual(b"[]", transport.get(GITHUB))
        self.assertEqual(b"[]", transport.get(BLOG))
        self.assertEqual("Bearer fixture-token", opener.requests[0].get_header("Authorization"))
        self.assertIsNone(opener.requests[1].get_header("Authorization"))
        v2 = PublicSourceHTTPTransport(SourceCatalog("2"), github_auth=auth)
        v2._opener = opener
        v2.get(HF_FEED)
        self.assertIsNone(opener.requests[2].get_header("Authorization"))
        with self.assertRaises(ValueError):
            v2.get("https://api.github.com/repos/vllm-project/vllm/releases?per_page=50&page=1")
        with self.assertRaises(ValueError):
            transport.get("https://api.github.com/user")
        self.assertEqual(1, auth.calls)

    def test_transient_source_failure_retries_once(self):
        class Opener:
            calls = 0

            def open(self, request, timeout):
                self.calls += 1
                if self.calls == 1:
                    raise urllib.error.URLError(TimeoutError("temporary timeout"))
                response = io.BytesIO(b"<rss/>")
                response.headers = {}
                return response

        transport = PublicSourceHTTPTransport(SourceCatalog())
        opener = Opener()
        transport._opener = opener
        self.assertEqual(b"<rss/>", transport.get(BLOG))
        self.assertEqual(2, opener.calls)

        class FailingOpener:
            calls = 0

            def open(self, request, timeout):
                self.calls += 1
                raise urllib.error.URLError(ConnectionResetError("temporary reset"))

        failing = FailingOpener()
        transport._opener = failing
        with self.assertRaises(urllib.error.URLError):
            transport.get(BLOG)
        self.assertEqual(2, failing.calls)

    def test_github_rate_limit_metadata_and_cooldown_prevent_immediate_retry(self):
        clock = [1000.0]

        class Opener:
            calls = 0

            def open(self, request, timeout):
                self.calls += 1
                if self.calls == 1:
                    raise urllib.error.HTTPError(
                        request.full_url, 403, "Forbidden",
                        {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1060"},
                        io.BytesIO(b"API rate limit exceeded"))
                response = io.BytesIO(b"[]")
                response.headers = {"X-RateLimit-Remaining": "59",
                                    "X-RateLimit-Reset": "2000"}
                return response

        transport = PublicSourceHTTPTransport(SourceCatalog(), clock=lambda: clock[0])
        opener = Opener()
        transport._opener = opener
        with self.assertRaises(GitHubRateLimited):
            transport.get(GITHUB)
        self.assertEqual({"limit": None, "remaining": 0, "reset_at": 1060,
                          "reason": "primary_rate_limit"}, transport.github_rate_limit())
        with self.assertRaises(GitHubRateLimited):
            transport.get(GITHUB)
        self.assertEqual(1, opener.calls)
        clock[0] = 1061
        self.assertEqual(b"[]", transport.get(GITHUB))
        self.assertEqual(2, opener.calls)
        self.assertEqual(59, transport.github_rate_limit()["remaining"])

    def test_brokered_github_token_requires_current_grant(self):
        now = datetime.now(timezone.utc)
        metadata = CredentialMetadataV1(
            "github-fixture", "github", "user", GITHUB_ACCOUNT, GITHUB_CLIENT_BINDING,
            GITHUB_BINDING, (GITHUB_SCOPE,), "active", now + timedelta(days=1), None,
            1, now, now)
        repo = CredentialMetadataRepository(self.db)
        repo.create(metadata)

        class Store:
            def has(self, ref, revision):
                return (ref, revision) == ("github-fixture", 1)

            def access_token(self, ref, revision):
                return "fixture-token"

        active = [True]
        store = Store()
        broker = GitHubPublicReadBroker(repo, store, lambda *args: active[0])
        auth = BrokerAuthorizedGitHubRead(broker, store, metadata, "grant")
        self.assertEqual("Bearer fixture-token", auth.bearer())
        with self.assertRaises(CredentialRejected):
            broker.activate_verified("unapproved-attempt", metadata.credential_ref)
        active[0] = False
        with self.assertRaises(CredentialRejected):
            auth.bearer()

    def test_revoked_grant_and_read_snapshot_binding(self):
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='grant'")
        reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("authorization_required", reply.status)
        self.assertEqual([], self.transport.calls)

    def test_second_release_page_failure_retains_partial_evidence(self):
        first_page = [release(i + 1) for i in range(50)]
        self.transport.replies[GITHUB] = json.dumps(first_page).encode()
        second = GITHUB.replace("page=1", "page=2")
        self.transport.replies[second] = OSError("later page failed")
        reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("incomplete", reply.status)
        self.assertTrue(reply.answer.read.result.data["items"])
        self.assertEqual("partial", reply.answer.coverage[0]["status"])
        self.assertNotIn("later page failed", reply.text)

    def test_third_release_page_finishes_window_without_false_page_limit(self):
        self.transport.replies[GITHUB] = json.dumps([
            release(index + 1) for index in range(50)]).encode()
        self.transport.replies[GITHUB.replace("page=1", "page=2")] = json.dumps([
            release(index + 51) for index in range(50)]).encode()
        third = GITHUB.replace("page=1", "page=3")
        self.transport.replies[third] = b"[]"
        reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("complete", reply.answer.coverage[0]["status"])
        self.assertIn(third, self.transport.calls)

    def test_read_requires_item_from_same_search_snapshot(self):
        reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("items", reply.status)
        snapshot = reply.answer.search.result.call_id
        provider = self.capability.skill.executor.registry.lookup("ai-research-read", "1.0").provider.shared
        from runtime.tool_adapters.base import ProviderRequest
        denied = provider.execute_read(ProviderRequest(
            "fixed-ai-research-read/v1", "read-2", "key", (
                "github-transformers", "blog-openai"),
            {"search_call_ref": snapshot, "item_refs": ["forged"],
             "max_chars_per_item": 100, "user_ref": "user", "grant_ref": "grant"}, None))
        self.assertEqual("denied", denied.status)
        self.assertIsNone(denied.payload)
        self.assertEqual([GITHUB, BLOG, ARTICLE], self.transport.calls)

    def test_truncated_excerpt_is_not_complete(self):
        item = release()
        item["body"] = "A" * 25000
        self.transport.replies[GITHUB] = json.dumps([item]).encode()
        self.transport.replies[BLOG] = b"<rss><channel/></rss>"
        reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("incomplete", reply.status)
        self.assertEqual("partial", reply.answer.read.result.status)
        self.assertTrue(reply.answer.read.result.data["items"][0]["truncated"])
        self.assertIn("检索或正文获取不完整", reply.text)

    def test_source_health_retains_last_success_and_logs_safe_events(self):
        with self.assertLogs("runtime.tool_adapters.ai_research", level="INFO") as captured:
            first = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("items", first.status)
        health = {source["source_id"]: source for source in first.source_health}
        self.assertEqual("GitHub Transformers Releases", health["github-transformers"]["source_name"])
        self.assertEqual("available", health["github-transformers"]["availability"])
        successful_at = health["github-transformers"]["last_successful_fetch"]
        self.assertEqual(NOW.isoformat(), successful_at)
        self.assertIsNone(health["github-transformers"]["error_reason"])
        events = [record for record in captured.records]
        self.assertEqual(2, sum(record.msg == "ai_research.source_fetch.start" for record in events))
        self.assertEqual(2, sum(record.msg == "ai_research.source_fetch.success" for record in events))
        self.assertTrue(all(hasattr(record, "source_id") and hasattr(record, "tool_call_id")
                            for record in events))

        self.transport.replies[GITHUB] = OSError("sensitive error detail")
        with self.assertLogs("runtime.tool_adapters.ai_research", level="INFO") as captured:
            second = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("incomplete", second.status)
        self.assertIn("检索或正文获取不完整", second.text)
        health = {source["source_id"]: source for source in second.source_health}
        self.assertEqual("unavailable", health["github-transformers"]["availability"])
        self.assertEqual("source_unavailable", health["github-transformers"]["error_reason"])
        self.assertEqual(successful_at, health["github-transformers"]["last_successful_fetch"])
        self.assertEqual(tuple(second.source_health), tuple(
            second.answer.search.result.data["source_health"]))
        failures = [record for record in captured.records
                    if record.msg == "ai_research.source_fetch.failure"]
        self.assertEqual(1, len(failures))
        self.assertEqual("source_unavailable", failures[0].reason_code)
        self.assertNotIn("sensitive error detail", str(captured.output))

    def test_all_sources_unavailable_has_distinct_status_and_health(self):
        self.transport.replies[GITHUB] = OSError("private")
        self.transport.replies[BLOG] = OSError("private")
        with self.assertLogs("runtime.tool_adapters.ai_research", level="WARNING"):
            reply = self.capability.ask("今天AI领域有什么更新")
        self.assertEqual("error", reply.status)
        self.assertIn("来源不可用", reply.text)
        self.assertNotIn("未找到更新", reply.text)
        self.assertTrue(all(source["availability"] == "unavailable"
                            for source in reply.source_health))

    def test_daily_briefing_partial_still_completes(self):
        self.transport.replies[GITHUB] = OSError("private")
        self.transport.replies[BLOG] = feed("Wed, 23 Sep 2026 01:00:00 GMT")
        with self.assertLogs("runtime.tool_adapters.ai_research", level="WARNING"):
            partial = tick(self.repo, NOW, agent=AIResearchBriefingGateway(self.capability))
        self.assertEqual("succeeded", partial["processed"][0]["outcome"])
        title = self.db.execute("SELECT title FROM notification_deliveries").fetchone()[0]
        self.assertIn("来源不完整", title)

    def test_daily_briefing_all_unavailable_still_completes(self):
        self.transport.replies[GITHUB] = OSError("private")
        self.transport.replies[BLOG] = OSError("private")
        with self.assertLogs("runtime.tool_adapters.ai_research", level="WARNING"):
            unavailable = tick(self.repo, NOW, agent=AIResearchBriefingGateway(self.capability))
        self.assertEqual("succeeded", unavailable["processed"][0]["outcome"])
        title = self.db.execute("SELECT title FROM notification_deliveries").fetchone()[0]
        self.assertIn("来源不可用", title)

    def test_daily_workflow_and_deduplicated_delivery(self):
        self.transport.replies[GITHUB] = json.dumps([
            release(published="2026-09-23T01:00:00Z")]).encode()
        self.transport.replies[BLOG] = feed("Wed, 23 Sep 2026 01:00:00 GMT")
        result = tick(self.repo, NOW, agent=AIResearchBriefingGateway(self.capability))
        self.assertEqual(1, len(result["created_events"]))
        self.assertEqual("succeeded", result["processed"][0]["outcome"],
                         [dict(row) for row in self.db.execute(
                             "SELECT status,failure_code FROM workflow_runs")])
        notice = self.db.execute("SELECT title,status FROM notification_deliveries").fetchone()
        self.assertEqual("delivered", notice["status"])
        self.assertIn("2026-09-23", notice["title"])
        again = tick(self.repo, NOW, agent=AIResearchBriefingGateway(self.capability))
        self.assertEqual([], again["created_events"])
        self.assertEqual(1, self.db.execute(
            "SELECT COUNT(*) FROM notification_deliveries").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
