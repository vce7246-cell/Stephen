import base64
import json
import logging
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from runtime.__main__ import tick
from runtime.conversation.wecom import WeComConfig
from runtime.core.clock import utc_text
from runtime.core.contracts_v1 import ApprovedDeliveryV1, VERSION
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.scheduler.service import Scheduler
from runtime.notifications.channels.wecom import WeComNotificationAdapter, wecom_channel_registry
from runtime.tasks.capability import TaskCapability, TaskConnection
from runtime.tasks.store import TaskStore
from runtime.workflows.personal_briefing import PersonalBriefingGateway
from runtime.workflows import personal_briefing_dev
from runtime.workflows.personal_briefing_dev import _schedule


NOW = datetime(2026, 10, 2, 0, 0, tzinfo=timezone.utc)


class RecordingOutbound:
    def __init__(self):
        self.calls = []

    def send_text(self, recipient, message):
        self.calls.append((recipient, message))


def config():
    return WeComConfig("corp", 1, "callback", base64.b64encode(b"x" * 32).decode()[:-1],
                       "secret", {"wecom-member": "local-user"})


class PersonalBriefingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "briefing.sqlite3")
        init_db(self.db)
        self.repository = Repository(self.db)
        self._grant([])

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def _grant(self, capabilities):
        stamp = utc_text(NOW)
        self.db.execute(
            """INSERT OR REPLACE INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,
             valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("daily-grant", "daily-personal-briefing", "local-user",
             json.dumps({"version": 1, "capabilities": capabilities}),
             json.dumps({"version": 1, "channels": ["wecom"]}), "Asia/Shanghai",
             utc_text(NOW - timedelta(days=1)), utc_text(NOW + timedelta(days=30)),
             stamp, stamp, stamp))

    def test_one_message_for_empty_and_unavailable_sources(self):
        _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self.db.execute("UPDATE schedules SET next_run_at=?", (utc_text(NOW - timedelta(seconds=1)),))
        outbound = RecordingOutbound()
        agent = PersonalBriefingGateway(user_ref="local-user", workflow_grant_id="daily-grant")
        result = tick(self.repository, NOW, agent=agent,
                      channels=wecom_channel_registry(config(), outbound))
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual(1, len(outbound.calls))
        self.assertEqual("wecom-member", outbound.calls[0][0])
        for label in ("日历：", "重要邮件：", "AI 研究：", "待办/提醒："):
            self.assertIn(label, outbound.calls[0][1])
        self.assertIn("无法核实", outbound.calls[0][1])
        tick(self.repository, NOW, agent=agent, channels=wecom_channel_registry(config(), outbound))
        self.assertEqual(1, len(outbound.calls))

    def test_one_shot_briefing_disables_itself_without_resuming_daily(self):
        _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self.db.execute("UPDATE schedules SET enabled=0 WHERE schedule_id=?",
                        ("personal-briefing:daily-grant",))
        due = NOW + timedelta(minutes=1)
        self.db.execute("""INSERT INTO schedules
            (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,
             timezone,enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
            VALUES ('briefing-acceptance','daily-personal-briefing','1','daily-grant','once',
                    'Asia/Shanghai',1,?,'run-once','forbid-overlap',?,?)""",
            (utc_text(due), utc_text(NOW), utc_text(NOW)))
        outbound = RecordingOutbound()
        agent = PersonalBriefingGateway(user_ref="local-user", workflow_grant_id="daily-grant")
        result = tick(self.repository, due, agent=agent,
                      channels=wecom_channel_registry(config(), outbound))
        self.assertEqual(1, len(result["created_events"]))
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual(1, len(outbound.calls))
        self.assertEqual(0, self.repository.one(
            "schedules", "schedule_id", "briefing-acceptance")["enabled"])
        self.assertEqual(0, self.repository.one(
            "schedules", "schedule_id", "personal-briefing:daily-grant")["enabled"])
        self.assertEqual([], tick(self.repository, due + timedelta(days=1), agent=agent,
                                  channels=wecom_channel_registry(config(), outbound))["created_events"])
        self.assertEqual(1, len(outbound.calls))

    def test_one_shot_briefing_without_grant_never_enqueues(self):
        self.db.execute("""INSERT INTO schedules
            (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,
             timezone,enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
            VALUES ('briefing-acceptance','daily-personal-briefing','1','daily-grant','once',
                    'Asia/Shanghai',1,?,'run-once','forbid-overlap',?,?)""",
            (utc_text(NOW), utc_text(NOW), utc_text(NOW)))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='daily-grant'")
        self.assertEqual([], Scheduler(self.repository).tick(NOW))
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM event_inbox").fetchone()[0])
        self.assertEqual(0, self.repository.one(
            "schedules", "schedule_id", "briefing-acceptance")["enabled"])

    def test_paused_briefing_allows_runner_startup_without_reenabling(self):
        _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self.db.execute("UPDATE schedules SET enabled=0 WHERE schedule_id=?",
                        ("personal-briefing:daily-grant",))
        original = dict(self.repository.one("schedules", "schedule_id",
                                            "personal-briefing:daily-grant"))
        status = Path(self.temp.name) / "runner-status.json"
        args = ["runner", "--db", str(Path(self.temp.name) / "briefing.sqlite3"),
                "--workflow-grant-id", "daily-grant", "--at", "08:00",
                "--startup-status-file", str(status)]
        def diagnostic_tick(*args, **kwargs):
            logging.getLogger("runtime.notifications.sender").error(
                "notification_id=offline run_id=offline stage=send category=transport")
            return {}

        with patch.object(sys, "argv", args), patch(
                "runtime.release.runner_startup.load_environment"), patch(
                "runtime.release.preflight.inspect", return_value={"ready": True}), patch.object(
                personal_briefing_dev.WeComConfig, "from_environment", return_value=config()), patch.object(
                personal_briefing_dev, "model_client", return_value=object()), patch.object(
                personal_briefing_dev, "WeComAPI", return_value=object()), patch.object(
                personal_briefing_dev, "wecom_channel_registry", return_value=object()), patch.object(
                personal_briefing_dev, "_active_capabilities", return_value=(None, None, None)), patch.object(
                personal_briefing_dev, "PersonalBriefingGateway", return_value=object()), patch.object(
                personal_briefing_dev, "tick", side_effect=diagnostic_tick) as run_tick, patch.object(
                personal_briefing_dev.time, "sleep", side_effect=KeyboardInterrupt), patch.object(
                personal_briefing_dev, "datetime", wraps=datetime) as runner_clock:
            runner_clock.now.return_value = NOW
            personal_briefing_dev.main()
        self.assertEqual("ready", json.loads(status.read_text())["state"])
        diagnostic_file = Path(self.temp.name) / ".release" / "notification_sender_errors.log"
        self.assertIn("notification_id=offline run_id=offline stage=send category=transport",
                      diagnostic_file.read_text(encoding="utf-8"))
        run_tick.assert_called_once()
        self.assertEqual(original, dict(self.repository.one(
            "schedules", "schedule_id", "personal-briefing:daily-grant")))

    def test_paused_briefing_skips_delivery_but_task_reminder_still_runs(self):
        _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self.db.execute("UPDATE schedules SET enabled=0,next_run_at=? WHERE schedule_id=?",
                        (utc_text(NOW - timedelta(seconds=1)), "personal-briefing:daily-grant"))
        stamp = utc_text(NOW)
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
             status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("task-grant", "personal-task-reminder", "local-user",
             json.dumps({"version": 1, "capabilities": ["task-manage"]}),
             json.dumps({"version": 1, "channels": ["wecom"]}), "Asia/Shanghai",
             utc_text(NOW - timedelta(days=1)), utc_text(NOW + timedelta(days=30)),
             stamp, stamp, stamp))
        task, _ = TaskStore(self.db).create(
            "local-user", "task-grant", "提交报告", NOW + timedelta(minutes=1),
            "Asia/Shanghai", NOW)
        self.db.execute("""INSERT INTO event_inbox
            (event_id,event_type,source,schedule_id,deduplication_key,occurred_at,
             received_at,data_classification,processing_status)
            VALUES ('historic-event','schedule.due','scheduler',?, 'historic-key',?,?,
                    'internal','dispatched')""",
            ("personal-briefing:daily-grant", utc_text(NOW - timedelta(days=1)), stamp))
        self.db.execute("""INSERT INTO workflow_runs
            (run_id,workflow_id,workflow_version,trigger_event_id,schedule_id,
             automation_grant_id,logical_date,status,created_at,updated_at)
            VALUES ('historic-run','daily-personal-briefing','1','historic-event',?,
                    'daily-grant','2026-10-01','blocked',?,?)""",
            ("personal-briefing:daily-grant", stamp, stamp))
        self.db.execute("""INSERT INTO notification_deliveries
            (notification_id,run_id,automation_grant_id,channel,recipient_ref,priority,
             data_classification,title,deduplication_key,status,created_at,updated_at)
            VALUES ('historic-notification','historic-run','daily-grant','wecom',
                    'local-user','normal','sensitive','redacted','historic-delivery',
                    'unknown',?,?)""", (stamp, stamp))
        outbound = RecordingOutbound()
        result = tick(self.repository, NOW + timedelta(minutes=2),
                      channels=wecom_channel_registry(config(), outbound))
        self.assertEqual(1, len(result["created_events"]))
        self.assertEqual("succeeded", result["processed"][0]["outcome"])
        self.assertEqual([("wecom-member", "提醒：提交报告")], outbound.calls)
        self.assertEqual(f"task:{task.task_id}", self.db.execute(
            "SELECT schedule_id FROM event_inbox WHERE event_id=?",
            (result["created_events"][0],)).fetchone()[0])
        self.assertEqual(0, self.db.execute(
            "SELECT count(*) FROM workflow_runs WHERE schedule_id=? AND status!='blocked'",
            ("personal-briefing:daily-grant",)).fetchone()[0])
        self.assertEqual("unknown", self.db.execute(
            "SELECT status FROM notification_deliveries WHERE notification_id='historic-notification'"
        ).fetchone()[0])

    def test_paused_briefing_still_rejects_invalid_grant_and_configuration(self):
        _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self.db.execute("UPDATE schedules SET enabled=0 WHERE schedule_id=?",
                        ("personal-briefing:daily-grant",))
        with self.assertRaisesRegex(ValueError, "differs from requested configuration"):
            _schedule(self.db, "daily-grant", "local-user", "09:00", NOW)
        self.db.execute("UPDATE automation_grants SET notification_scope_json=? WHERE grant_id='daily-grant'",
                        (json.dumps({"version": 1, "channels": []}),))
        with self.assertRaisesRegex(ValueError, "confirmed personal briefing WeCom Grant required"):
            _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self.db.execute("UPDATE automation_grants SET notification_scope_json=? WHERE grant_id='daily-grant'",
                        (json.dumps({"version": 1, "channels": ["wecom"]}),))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='daily-grant'")
        with self.assertRaisesRegex(ValueError, "confirmed personal briefing WeCom Grant required"):
            _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self.assertEqual(0, self.repository.one(
            "schedules", "schedule_id", "personal-briefing:daily-grant")["enabled"])

    def test_workflow_grant_cannot_include_capability_permissions(self):
        self._grant(["gmail-read"])
        with self.assertRaises(ValueError):
            _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self._grant([])
        self.db.execute("UPDATE automation_grants SET scope_json=? WHERE grant_id='daily-grant'",
                        (json.dumps({"version": 1, "capabilities": [], "accounts": ["mail"]}),))
        with self.assertRaises(ValueError):
            _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)

    def test_revocation_stops_schedule(self):
        _schedule(self.db, "daily-grant", "local-user", "08:00", NOW)
        self.db.execute("UPDATE schedules SET next_run_at=?", (utc_text(NOW - timedelta(seconds=1)),))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='daily-grant'")
        outbound = RecordingOutbound()
        result = tick(self.repository, NOW, agent=PersonalBriefingGateway(
            user_ref="local-user", workflow_grant_id="daily-grant"),
                      channels=wecom_channel_registry(config(), outbound))
        self.assertEqual([], result["processed"])
        self.assertEqual([], outbound.calls)

    def test_wecom_adapter_rejects_other_user_and_oversized_message(self):
        outbound = RecordingOutbound()
        adapter = WeComNotificationAdapter(config(), outbound)
        delivery = ApprovedDeliveryV1(VERSION, "notice", "wecom", "other-user", "brief",
                                      "sensitive", "once")
        with self.assertRaises(ValueError):
            adapter.send(delivery)
        delivery = ApprovedDeliveryV1(VERSION, "notice", "wecom", "local-user", "中" * 700,
                                      "sensitive", "once")
        with self.assertRaises(ValueError):
            adapter.send(delivery)
        self.assertEqual([], outbound.calls)

    def test_model_cannot_remove_partial_notice_or_add_citation(self):
        class Model:
            def complete_briefing(self, _):
                return json.dumps({"calendar": "无日程", "email": "无邮件",
                                   "research": "最新消息 https://unapproved.example/"})

        gateway = PersonalBriefingGateway(user_ref="local-user", workflow_grant_id="daily-grant",
                                          response_model=Model())
        text = gateway._synthesize({"calendar": "日历暂不可用，无法判断是否有安排。",
                                    "email": "最近 7 天未找到重要邮件。",
                                    "research": "部分来源暂不可用。可信来源 https://example.org/a"})
        self.assertIn("部分来源暂不可用", text)
        self.assertIn("https://example.org/a", text)
        self.assertNotIn("unapproved.example", text)

    def test_empty_calendar_and_no_important_mail_are_distinct_from_unavailable(self):
        gateway = PersonalBriefingGateway(user_ref="local-user", workflow_grant_id="daily-grant")
        text = gateway._synthesize({
            "calendar": "2026-10-02 未找到日程安排。",
            "email": "最近 7 天未找到重要邮件。",
            "research": "指定来源暂不可用，无法生成可信简报。",
        })
        self.assertIn("未找到日程安排", text)
        self.assertIn("未找到重要邮件", text)
        self.assertIn("来源暂不可用", text)

    def test_final_briefing_keeps_research_counts_and_no_recommendation_reason(self):
        counts = "本次发现 30 条，已逐篇读取 24 条，其中可靠正文 12 条。未逐篇读取其余条目。"
        citation = "来源：source https://example.org/post"
        reason = "综合模型不可用，这次不推荐具体条目。"
        model = SimpleNamespace(complete_briefing=lambda evidence: json.dumps(
            {**evidence, "research": citation}))
        gateway = PersonalBriefingGateway(user_ref="user", workflow_grant_id="grant", response_model=model)
        sections = dict(calendar="无", email="无", research="\n".join([reason, counts, citation]))
        for text in (gateway._synthesize(sections), gateway._compact(sections)):
            self.assertIn(counts, text)
            self.assertIn(reason, text)

    def test_response_model_selects_only_attributable_evidence(self):
        class Model:
            def __init__(self):
                self.calls = 0

            def complete_briefing(self, evidence):
                self.calls += 1
                return json.dumps({"calendar": evidence["calendar"],
                                   "email": evidence["email"],
                                   "research": evidence["research"]}, ensure_ascii=False)

        model = Model()
        gateway = PersonalBriefingGateway(user_ref="local-user", workflow_grant_id="daily-grant",
                                          response_model=model)
        text = gateway._synthesize({"calendar": "今天无安排。", "email": "未找到重要邮件。",
                                    "research": "AI 来源 https://example.org/post"})
        self.assertEqual(1, model.calls)
        self.assertIn("https://example.org/post", text)
        self.assertIn("待办/提醒：尚未接入待办来源", text)

    def test_research_source_error_keeps_sanitized_reason_but_unknown_does_not(self):
        capability = SimpleNamespace(connection=SimpleNamespace(user_ref="local-user"))
        gateway = PersonalBriefingGateway(
            user_ref="local-user", workflow_grant_id="daily-grant", ai_research=capability)
        request = SimpleNamespace(invocation_id="invocation", workflow_run_id="run")
        message = "指定来源不可用：GitHub（timeout）；OpenAI（source_unavailable）。"
        with patch("runtime.workflows.personal_briefing.Harness") as harness_type:
            harness = harness_type.return_value
            harness.continue_task.return_value = SimpleNamespace(state="blocked", text=message)
            task = SimpleNamespace(pending_status="error", observations=[SimpleNamespace(status="error")])
            harness._task.return_value = task
            text, observed = gateway._read(
                request, "research", "ai_research.search", ("ai_research.search",),
                "最近AI有什么更新？", "AI 研究来源暂不可用。")
            self.assertEqual(message, text)
            self.assertIs(task, observed)
            task.pending_status = None
            text, _ = gateway._read(
                request, "research", "ai_research.search", ("ai_research.search",),
                "最近AI有什么更新？", "AI 研究来源暂不可用。")
            self.assertEqual("AI 研究来源暂不可用。", text)

    def test_briefing_reads_existing_pending_tasks_without_writes(self):
        stamp = utc_text(NOW)
        self.db.execute(
            """INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,
             valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("task-grant", "personal-task-reminder", "local-user",
             json.dumps({"version": 1, "capabilities": ["task-manage"]}),
             json.dumps({"version": 1, "channels": ["wecom"]}), "Asia/Shanghai",
             utc_text(NOW - timedelta(days=1)), utc_text(NOW + timedelta(days=30)),
             stamp, stamp, stamp))
        task, _ = TaskStore(self.db).create(
            "local-user", "task-grant", "核对本地待办", NOW + timedelta(days=2),
            "Asia/Shanghai", NOW)
        capability = TaskCapability(
            self.repository, TaskConnection("local-user", "task-grant", "Asia/Shanghai"),
            clock=lambda: NOW)
        gateway = PersonalBriefingGateway(
            user_ref="local-user", workflow_grant_id="daily-grant", tasks=capability)
        before = self.db.total_changes
        summary = gateway._task_summary()
        self.assertEqual(before, self.db.total_changes)
        self.assertIn("核对本地待办", summary)
        self.assertNotIn(task.task_id, summary)
        self.assertIn("核对本地待办", gateway._synthesize(
            {"calendar": "无日程", "email": "无邮件", "research": "来源不可用"}, summary))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='task-grant'")
        self.assertIn("暂不可用", gateway._task_summary())

    def test_compression_keeps_research_citation_and_partial_notice(self):
        text = PersonalBriefingGateway._compact({
            "calendar": "今天的安排：09:00 会议",
            "email": "最近 7 天未找到重要邮件。",
            "research": ("以下总结基于当前成功获取的来源，部分来源暂不可用。\n"
                         "[1] 来源支持的事实\n一句话结论：发布了新版本。\n"
                         "发生了什么：发布说明列出更新。\n助手解释\n"
                         "为什么值得关注：可追踪版本变化。\n怎么理解：先核对原文。\n"
                         "原始来源和日期：github-transformers，2026-10-02，"
                         "https://github.com/huggingface/transformers/releases/tag/v1"),
        })
        self.assertIn("部分来源暂不可用", text)
        self.assertIn("一句话结论", text)
        self.assertIn("https://github.com/huggingface/transformers/releases/tag/v1", text)

    def test_compression_keeps_research_core_judgment(self):
        excerpt = PersonalBriefingGateway._research_excerpt(
            "指定来源的更新：\n核心判断（助手归纳）：两篇发布值得一起关注。\n"
            "综合理解（非独立核验）：两者不能互相证明。\n"
            "[1] 来源支持的事实\n一句话结论：发布了新版本。\n"
            "原始来源和日期：github-transformers，2026-10-02，"
            "https://github.com/huggingface/transformers/releases/tag/v1")
        self.assertIn("核心判断（助手归纳）", excerpt)
        self.assertIn("非独立核验", excerpt)
        self.assertIn("https://github.com/huggingface/transformers/releases/tag/v1", excerpt)

    def test_compression_distinguishes_excerpt_limit_and_unread_items(self):
        excerpt = PersonalBriefingGateway._research_excerpt(
            "指定来源已获取，但部分条目或正文仅取得摘录。来源覆盖不完整。\n"
            "本次发现 5 条，深入阅读 3 条；未逐篇阅读其余条目。\n"
            "核心判断（助手归纳）：仅基于已阅读的条目。")
        self.assertIn("部分内容仅有摘录", excerpt)
        self.assertIn("未逐篇阅读其余条目", excerpt)
        self.assertNotIn("部分来源暂不可用", excerpt)

    def test_compression_keeps_verified_research_evidence_and_specific_gap(self):
        excerpt = PersonalBriefingGateway._research_excerpt(
            "最近 7 天（指定来源）值得关注的更新：\n"
            "核心判断（助手归纳）：有可复现的技术变化。\n"
            "[1] Release v1\n"
            "原文证据：The release adds a tokenizer option.\n"
            "为什么值得学：可了解可选能力。\n"
            "来源：github-transformers，2026-10-10，"
            "https://github.com/huggingface/transformers/releases/tag/v1\n"
            "检索说明：仅依据已核对的内容；PyTorch Blog：订阅源窗口可能未覆盖全部文章")
        self.assertIn("原文证据：The release adds", excerpt)
        self.assertIn("订阅源窗口可能未覆盖全部文章", excerpt)
        self.assertNotIn("部分内容未完整取得", excerpt)
        self.assertIn("https://github.com/huggingface/transformers/releases/tag/v1", excerpt)


if __name__ == "__main__":
    unittest.main()
