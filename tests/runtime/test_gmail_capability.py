import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from runtime.credentials import CredentialRejected, MockCredentialBroker
from runtime.gmail import (GmailCapability, GmailConnection, GmailGrantChecker,
                           GmailReadContext)
from runtime.tool_adapters.google_gmail import (GMAIL_BINDING, GMAIL_READ_SCOPE,
                                                GmailReply, GmailTransportError)


NOW = datetime(2026, 9, 23, 4, tzinfo=timezone.utc)


def detail(message_id, subject="Report", labels=None, timestamp=None):
    return {"id": message_id, "internalDate": str(int((timestamp or NOW).timestamp() * 1000)),
            "labelIds": labels or ["INBOX", "IMPORTANT", "UNREAD"],
            "payload": {"headers": [{"name": "From", "value": "Alice <a@example.com>"},
                                    {"name": "Subject", "value": subject}]},
            "snippet": "never expose body", "body": "secret"}


class FakeTransport:
    def __init__(self):
        self.pages = [GmailReply(200, {"messages": [{"id": "m1"}]})]
        self.details = {"m1": GmailReply(200, detail("m1"))}
        self.calls = []

    def list_messages(self, request, lease):
        self.calls.append(("list", request, lease))
        return self.pages.pop(0)

    def get_message(self, request, lease):
        self.calls.append(("get", request, lease))
        return self.details[request.message_id]


class GmailCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.active = True
        self.broker = MockCredentialBroker(
            lambda *args: self.active and args == ("grant", "user", "account", "inbox"),
            clock=lambda: NOW)
        credential = self.broker.bind_mock(
            provider="google", local_user_ref="user", account_ref="account",
            client_binding_ref="gmail-client", provider_binding_ref=GMAIL_BINDING,
            granted_scopes=(GMAIL_READ_SCOPE,), access_expires_at=NOW + timedelta(hours=1))
        self.connection = GmailConnection("user", "account", "inbox", "grant",
                                          "gmail-client", "Asia/Shanghai", credential.credential_ref)
        self.transport = FakeTransport()
        self.capability = GmailCapability(
            self.broker, self.transport, self.connection,
            GmailGrantChecker(self.connection, lambda *args: self.active and args == (
                "grant", "user", "account", "inbox")), clock=lambda: NOW)

    def test_today_user_query_metadata_only(self):
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual("messages", reply.status)
        self.assertIn("Report", reply.text)
        self.assertEqual("gmail-read-result-v1", reply.answer.outcome.result.data["schema"])
        self.assertEqual("sensitive", self.capability.skill.build_call(
            "查看今天邮件", NOW, NOW + timedelta(hours=1), "Asia/Shanghai",
            GmailReadContext(
                "account", "inbox", "user", "grant", "run", "agent", "step", "call")
        ).data_classification)
        model = self.transport.calls[0][1].params
        self.assertEqual(["INBOX"], model["labelIds"])
        self.assertEqual("me", model["userId"])
        self.assertEqual("METADATA", self.transport.calls[1][1].params["format"])
        serialized = json.dumps(reply.answer.outcome.result.to_dict())
        for secret in ("never expose body", "secret", "a@example.com",
                       self.connection.credential_ref, "m1"):
            self.assertNotIn(secret, serialized)

    def test_negated_detail_list_still_respects_grant(self):
        request = "只列未读邮件发件人和主题，不需要读取正文或附件内容"
        self.active = False
        reply = self.capability.ask(request)
        self.assertEqual("denied", reply.status)
        self.assertIn("未获批准", reply.text)
        self.assertEqual([], self.transport.calls)

    def test_yesterday_mail_uses_local_calendar_day(self):
        self.assertTrue(self.capability.matches("昨天收到了哪些文件"))
        self.assertTrue(self.capability.matches("昨天收到了哪些邮件"))
        self.assertTrue(self.capability.matches("昨日的邮件"))
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", timestamp=NOW - timedelta(days=1)))
        reply = self.capability.ask("昨天收到了哪些邮件")
        self.assertEqual("messages", reply.status)
        self.assertIn("2026-09-22", reply.text)
        self.assertEqual("date", reply.answer.outcome.result.data["selection"])
        self.assertEqual("2026-09-22", reply.answer.outcome.result.data["window_start"][:10])
        self.assertEqual("2026-09-23", reply.answer.outcome.result.data["window_end"][:10])
        self.assertEqual("METADATA", self.transport.calls[1][1].params["format"])

    def test_yesterday_files_lists_only_named_attachments(self):
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", timestamp=NOW - timedelta(days=1)))
        self.transport.details["m1"].body["payload"]["parts"] = [
            {"filename": "报价单.pdf", "body": {"data": "private body"}},
            {"filename": "", "parts": [{"filename": "明细.xlsx"}]}]
        reply = self.capability.ask("昨天收到了哪些文件")
        self.assertEqual("messages", reply.status)
        self.assertIn("报价单.pdf", reply.text)
        self.assertIn("明细.xlsx", reply.text)
        self.assertIn("\n", reply.text)
        self.assertEqual("FULL", self.transport.calls[1][1].params["format"])
        self.assertNotIn("body", self.transport.calls[1][1].params["fields"])
        self.assertNotIn("private body", json.dumps(reply.answer.outcome.result.to_dict()))

    def test_file_query_omits_messages_without_files(self):
        reply = self.capability.ask("昨天收到了哪些文件")
        self.assertEqual("empty", reply.status)
        self.assertIn("检查 1 封候选邮件", reply.text)
        self.assertIn("未找到附件文件名", reply.text)

    def test_file_query_distinguishes_no_mail_from_no_attachment(self):
        self.transport.pages = [GmailReply(200, {})]
        reply = self.capability.ask("昨天收到了哪些文件")
        self.assertEqual("empty", reply.status)
        self.assertIn("收件箱没有邮件", reply.text)

    def test_sender_file_query_keeps_sender_filter(self):
        self.assertEqual("Alice", self.capability.skill.sender_filter(
            "来自Alice的附件邮件"))
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", timestamp=NOW - timedelta(hours=1)))
        self.transport.details["m1"].body["payload"]["parts"] = [
            {"filename": "报价单.pdf"}]
        reply = self.capability.ask("来自Alice的附件邮件")
        self.assertEqual("messages", reply.status)
        self.assertEqual("Alice", reply.answer.outcome.result.data["sender_filter"])

    def test_subject_keyword_filters_existing_metadata(self):
        self.transport.pages = [GmailReply(200, {"messages": [
            {"id": "m1"}, {"id": "m2"}]})]
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", "本月发票", timestamp=NOW - timedelta(days=1)))
        self.transport.details["m2"] = GmailReply(200, detail(
            "m2", "普通通知", timestamp=NOW - timedelta(days=1)))
        reply = self.capability.ask("昨天主题包含发票的邮件")
        self.assertEqual("messages", reply.status)
        self.assertEqual("发票", reply.answer.outcome.result.data["subject_filter"])
        self.assertIn("本月发票", reply.text)
        self.assertNotIn("普通通知", reply.text)
        self.assertEqual("METADATA", self.transport.calls[1][1].params["format"])
        self.assertNotIn("发票", self.transport.calls[0][1].params["q"])

    def test_subject_only_uses_seven_day_window_and_incomplete_stays_incomplete(self):
        self.assertTrue(self.capability.matches("查主题包含发票的邮件"))
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", "普通通知", timestamp=NOW - timedelta(days=1)))
        reply = self.capability.ask("查主题包含发票的邮件")
        self.assertEqual("empty", reply.status)
        self.assertIn("未找到", reply.text)
        self.assertEqual(NOW - timedelta(days=7), datetime.fromisoformat(
            reply.answer.outcome.result.data["window_start"]))
        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}],
                                                  "nextPageToken": "next"}),
                                GmailReply(503, {})]
        partial = self.capability.ask("查主题包含发票的邮件")
        self.assertEqual("incomplete", partial.status)
        self.assertNotIn("未找到邮件", partial.text)

    def test_subject_keyword_requires_explicit_value(self):
        reply = self.capability.ask("查主题包含的邮件")
        self.assertEqual("needs_input", reply.status)
        self.assertEqual([], self.transport.calls)

    def test_date_sender_subject_and_unread_are_all_enforced(self):
        self.transport.pages = [GmailReply(200, {"messages": [
            {"id": "m1"}, {"id": "m2"}, {"id": "m3"}]})]
        self.transport.details = {
            "m1": GmailReply(200, detail("m1", "发票", timestamp=NOW - timedelta(days=1))),
            "m2": GmailReply(200, detail("m2", "通知", timestamp=NOW - timedelta(days=1))),
            "m3": GmailReply(200, detail("m3", "发票", labels=["INBOX"],
                                         timestamp=NOW - timedelta(days=1))),
        }
        reply = self.capability.ask("昨天来自Alice的主题包含发票的未读邮件")
        self.assertEqual("messages", reply.status)
        self.assertEqual(1, len(reply.answer.messages))
        self.assertEqual("Alice", reply.answer.outcome.result.data["sender_filter"])
        self.assertEqual("发票", reply.answer.outcome.result.data["subject_filter"])
        self.assertIn("is:unread", self.transport.calls[0][1].params["q"])
        self.assertIn("发票", reply.text)
        self.assertNotIn("通知", reply.text)

    def test_subject_with_date_like_text_is_not_a_date_filter_or_attachment_request(self):
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", "10.08文件", timestamp=NOW - timedelta(days=1)))
        reply = self.capability.ask("主题包含10.08文件的邮件")
        self.assertEqual("messages", reply.status)
        self.assertEqual(NOW - timedelta(days=7), datetime.fromisoformat(
            reply.answer.outcome.result.data["window_start"]))
        self.assertEqual("10.08文件", reply.answer.outcome.result.data["subject_filter"])
        self.assertFalse(reply.answer.outcome.result.data["include_attachments"])
        self.assertEqual("METADATA", self.transport.calls[1][1].params["format"])

    def test_subject_word_from_does_not_become_sender_filter(self):
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", "来自Bob的通知", timestamp=NOW - timedelta(days=1)))
        reply = self.capability.ask("主题包含来自Bob的邮件")
        self.assertEqual("messages", reply.status)
        self.assertIsNone(reply.answer.outcome.result.data["sender_filter"])

    def test_relative_and_flexible_calendar_dates(self):
        phrases = ("前天收到了哪些邮件", "9.21的邮件", "9/21的邮件",
                   "9-21的邮件", "9月21号的邮件", "2026/09/21的邮件",
                   "2026.09.21的邮件", "2026年9月21号的邮件")
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertTrue(self.capability.matches(phrase))
                self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}]})]
                self.transport.details["m1"] = GmailReply(200, detail(
                    "m1", timestamp=NOW - timedelta(days=2)))
                reply = self.capability.ask(phrase)
                self.assertEqual("messages", reply.status)
                self.assertEqual("2026-09-21", reply.answer.outcome.result.data["window_start"][:10])
                self.assertEqual("2026-09-22", reply.answer.outcome.result.data["window_end"][:10])

    def test_recent_three_day_mail_window(self):
        for phrase in ("最近三天以来的邮件", "过去3天的邮件", "近三天未读邮件"):
            with self.subTest(phrase=phrase):
                self.assertTrue(self.capability.matches(phrase))
                self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}]})]
                self.transport.details["m1"] = GmailReply(200, detail(
                    "m1", timestamp=NOW - timedelta(days=2)))
                reply = self.capability.ask(phrase)
                self.assertEqual("messages", reply.status)
                data = reply.answer.outcome.result.data
                self.assertEqual(NOW - timedelta(days=3), datetime.fromisoformat(
                    data["window_start"]))
                self.assertEqual(NOW, datetime.fromisoformat(data["window_end"]))
                self.assertIn("最近 3 天", reply.text)
        self.assertEqual("unsupported", self.capability.ask("最近十天的邮件").status)

    def test_combined_day_and_recent_window_reports_both_groups(self):
        self.transport.pages = [GmailReply(200, {"messages": [
            {"id": "m1"}, {"id": "m2"}, {"id": "m3"}]})]
        self.transport.details = {
            "m1": GmailReply(200, detail("m1", "Only that day",
                                         timestamp=NOW - timedelta(days=3, hours=11))),
            "m2": GmailReply(200, detail("m2", "In both ranges",
                                         timestamp=NOW - timedelta(days=2, hours=22))),
            "m3": GmailReply(200, detail("m3", "Only recent",
                                         timestamp=NOW - timedelta(days=1))),
        }
        reply = self.capability.ask("大前天当天和最近三天都收到了哪些邮件")
        self.assertEqual("messages", reply.status)
        self.assertEqual("2026-09-20", reply.answer.outcome.result.data["window_start"][:10])
        self.assertEqual(NOW, datetime.fromisoformat(
            reply.answer.outcome.result.data["window_end"]))
        self.assertEqual(2, reply.text.count("In both ranges"))
        first, second = reply.text.split("\n\n", 1)
        self.assertIn("2026-09-20", first)
        self.assertIn("Only that day", first)
        self.assertNotIn("Only recent", first)
        self.assertIn("最近 3 天", second)
        self.assertIn("Only recent", second)
        self.assertNotIn("Only that day", second)

    def test_mail_list_uses_one_line_per_message(self):
        self.transport.pages = [GmailReply(200, {"messages": [
            {"id": "m1"}, {"id": "m2"}]})]
        self.transport.details["m2"] = GmailReply(200, detail("m2", "Second"))
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual("messages", reply.status)
        lines = reply.text.splitlines()
        self.assertIn("2 封", lines[0])
        self.assertEqual(3, len(lines))
        self.assertIn("Report", lines[1])
        self.assertIn("Second", lines[2])
        self.assertNotIn("；", reply.text)

    def test_combined_query_rejects_unbounded_union(self):
        reply = self.capability.ask("查看9月1日和最近七天的邮件")
        self.assertEqual("unsupported", reply.status)
        self.assertIn("请分开询问", reply.text)
        self.assertEqual([], self.transport.calls)

    def test_correction_prefers_requested_range_over_wrong_previous_range(self):
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", timestamp=NOW - timedelta(days=1)))
        reply = self.capability.ask(
            "我不是问你最近三天都收到了哪些邮件吗，怎么只回复大前天当天的")
        self.assertEqual("messages", reply.status)
        self.assertIn("最近 3 天", reply.text)
        self.assertNotIn("2026-09-20的邮件", reply.text)
        self.assertEqual(NOW - timedelta(days=3), datetime.fromisoformat(
            reply.answer.outcome.result.data["window_start"]))

    def test_incomplete_combined_query_does_not_claim_empty_group(self):
        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}],
                                                  "nextPageToken": "next"}),
                                GmailReply(503, {"error": "private"})]
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", timestamp=NOW - timedelta(days=3, hours=11)))
        reply = self.capability.ask("大前天和最近三天的邮件")
        self.assertEqual("incomplete", reply.status)
        self.assertIn("不能认定任一范围为空", reply.text)
        self.assertIn("尚未获取到可靠邮件详情", reply.text)
        self.assertNotIn("未找到邮件", reply.text)
        self.assertNotIn("private", reply.text)

    def test_long_mail_list_keeps_whole_lines_within_wecom_limit(self):
        messages = tuple({"received_at": NOW.isoformat(), "sender_display": "发件人" * 30,
                          "subject": "标题" * 60} for _ in range(50))
        answer = SimpleNamespace(status="messages", messages=messages, complete=True)
        text = self.capability._message(answer, "今天")
        self.assertLessEqual(len(text.encode("utf-8")), 2048)
        self.assertIn("另有", text.splitlines()[-1])

    def test_day_before_yesterday_is_one_local_day(self):
        self.assertTrue(self.capability.matches("大前天的邮件"))
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", timestamp=NOW - timedelta(days=3)))
        reply = self.capability.ask("大前天的邮件")
        self.assertEqual("messages", reply.status)
        self.assertEqual("2026-09-20", reply.answer.outcome.result.data["window_start"][:10])
        self.assertEqual("2026-09-21", reply.answer.outcome.result.data["window_end"][:10])

    def test_yearless_date_uses_most_recent_past_occurrence(self):
        from datetime import date

        self.assertEqual(date(2025, 12, 31), self.capability.skill.requested_date(
            "12.31的邮件", date(2026, 1, 2)))
        self.assertEqual(date(2024, 2, 29), self.capability.skill.requested_date(
            "2月29日邮件", date(2026, 10, 10)))
        self.assertEqual("date", self.capability.skill.intent("前天收到了哪些文件"))
        self.assertEqual("unsupported", self.capability.ask("查看2月30号的邮件").status)

    def test_empty_and_important_selection(self):
        self.transport.pages = [GmailReply(200, {})]
        empty = self.capability.ask("查看今天邮件")
        self.assertEqual("empty", empty.status)
        self.assertIn("未找到邮件", empty.text)
        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}]})]
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", timestamp=NOW - timedelta(hours=1)))
        important = self.capability.ask("最近有什么重要邮件")
        self.assertEqual("messages", important.status)
        self.assertIn("最近 7 天", important.text)

    def test_unread_sender_and_requested_date_queries(self):
        self.transport.details["m1"] = GmailReply(200, detail(
            "m1", timestamp=NOW - timedelta(hours=1)))
        unread = self.capability.ask("有没有未读邮件")
        self.assertEqual("messages", unread.status)
        self.assertTrue(all(message["unread"] for message in unread.answer.messages))
        self.assertIn("is:unread", self.transport.calls[-2][1].params["q"])

        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}]})]
        sender = self.capability.ask("查看来自 Alice 的邮件")
        self.assertEqual("messages", sender.status)
        self.assertEqual("Alice", sender.answer.messages[0]["sender_display"])
        self.assertNotIn("Alice", self.transport.calls[-2][1].params["q"])

        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}]})]
        dated = self.capability.ask("查看 9月23日的邮件")
        self.assertEqual("messages", dated.status, dated.answer.outcome.result.error)
        self.assertEqual("2026-09-23", dated.answer.outcome.result.data["window_start"][:10])

        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}]})]
        combined = self.capability.ask("查看 9月23日来自 Alice 的未读邮件")
        self.assertEqual("messages", combined.status)
        self.assertTrue(all(message["unread"] for message in combined.answer.messages))
        self.assertEqual("Alice", combined.answer.messages[0]["sender_display"])

    def test_pagination_and_duplicate_messages(self):
        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}],
                                            "nextPageToken": "next"}),
                                GmailReply(200, {"messages": [{"id": "m1"}, {"id": "m2"}]})]
        self.transport.details["m2"] = GmailReply(200, detail("m2", "Second"))
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual(2, len(reply.answer.messages))
        self.assertEqual(2, len([c for c in self.transport.calls if c[0] == "get"]))
        self.assertEqual("next", self.transport.calls[-2][1].params["pageToken"])

    def test_partial_not_empty_and_later_page_failure(self):
        self.transport.pages = [GmailReply(200, {"nextPageToken": "next"}),
                                GmailReply(503, {"error": "raw secret"})]
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual("incomplete", reply.status)
        self.assertFalse(reply.answer.complete)
        self.assertIn("不能认定收件箱为空", reply.text)
        self.assertNotIn("raw secret", json.dumps(reply.answer.outcome.result.to_dict()))

    def test_provider_failure_and_detail_failure(self):
        self.transport.pages = [GmailReply(503, {"error": "raw secret"})]
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual("error", reply.status)
        self.assertEqual("provider_server_error", reply.answer.outcome.result.error["code"])
        self.assertIn("诊断码：provider_server_error", reply.text)
        self.assertNotIn("raw secret", reply.text)
        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}]})]
        self.transport.details["m1"] = GmailReply(503, {})
        self.assertEqual("incomplete", self.capability.ask("查看今天邮件").status)

    def test_http_and_transport_diagnostics_do_not_expose_details(self):
        for status, code in ((400, "provider_bad_request"),
                             (404, "provider_not_found"),
                             (418, "provider_http_error")):
            with self.subTest(status=status):
                self.transport.pages = [GmailReply(status, {"error": "raw secret"})]
                reply = self.capability.ask("有没有未读邮件")
                self.assertEqual(code, reply.answer.outcome.result.error["code"])
                self.assertIn(f"诊断码：{code}", reply.text)
                self.assertNotIn("raw secret", reply.text)

        def unavailable(request, lease):
            raise OSError("private network details")

        self.transport.list_messages = unavailable
        reply = self.capability.ask("有没有未读邮件")
        self.assertEqual("transport_unavailable", reply.answer.outcome.result.error["code"])
        self.assertIn("诊断码：transport_unavailable", reply.text)
        self.assertNotIn("private network details", reply.text)

        def network_failure(request, lease):
            raise GmailTransportError("transport_network")

        self.transport.list_messages = network_failure
        reply = self.capability.ask("有没有未读邮件")
        self.assertEqual("transport_network", reply.answer.outcome.result.error["code"])
        self.assertIn("诊断码：transport_network", reply.text)

    def test_generic_failure_diagnostic_never_reflects_arbitrary_error_text(self):
        answer = SimpleNamespace(
            status="error", outcome=SimpleNamespace(
                result=SimpleNamespace(error={"code": "private-mail-value"})))
        self.assertIn("诊断码：unclassified", self.capability._message(answer, "今天"))
        self.assertNotIn("private-mail-value", self.capability._message(answer, "今天"))

    def test_binding_mismatch_diagnostic_uses_only_safe_code(self):
        def reject(request, lease):
            raise CredentialRejected("binding_mismatch")

        self.transport.list_messages = reject
        reply = self.capability.ask("有没有未读邮件")
        self.assertEqual("denied", reply.status)
        self.assertIn("诊断码：binding_mismatch", reply.text)

    def test_revoked_credential_and_grant(self):
        self.broker.revoke(self.connection.credential_ref, "user", "disconnect")
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual("authorization_required", reply.status)
        self.assertEqual([], self.transport.calls)
        self.active = False
        self.assertEqual("authorization_required", self.capability.ask("查看今天邮件").status)

    def test_grant_revoked_mid_read_discards_results(self):
        original = self.transport.get_message

        def revoke(request, lease):
            response = original(request, lease)
            self.active = False
            return response

        self.transport.get_message = revoke
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual("denied", reply.status)
        self.assertIsNone(reply.answer.outcome.result.data)

    def test_insufficient_scope_does_not_reuse_calendar_credential(self):
        other = self.broker.bind_mock(
            provider="google", local_user_ref="user", account_ref="account",
            client_binding_ref="gmail-client", provider_binding_ref=GMAIL_BINDING,
            granted_scopes=("https://www.googleapis.com/auth/calendar.readonly",),
            access_expires_at=NOW + timedelta(hours=1))
        connection = GmailConnection("user", "account", "inbox", "grant", "gmail-client",
                                     "Asia/Shanghai", other.credential_ref)
        capability = GmailCapability(self.broker, self.transport, connection,
                                     GmailGrantChecker(connection, lambda *args: True),
                                     clock=lambda: NOW)
        reply = capability.ask("查看今天邮件")
        self.assertEqual("denied", reply.status)
        self.assertEqual("insufficient_scope", reply.answer.outcome.result.error["code"])
        self.assertEqual([], self.transport.calls)

    def test_revoked_access_during_detail_discards_prior_messages(self):
        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}, {"id": "m2"}]})]
        self.transport.details["m2"] = GmailReply(401, {"error": "do not leak"})
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual("denied", reply.status)
        self.assertEqual("reauth_required", reply.answer.outcome.result.error["code"])
        self.assertIsNone(reply.answer.outcome.result.data)
        self.assertNotIn("Report", reply.text)

    def test_page_budget_and_no_importance_inference(self):
        self.transport.pages = [GmailReply(200, {"messages": [{"id": "m1"}],
                                            "nextPageToken": f"p{i}"}) for i in range(3)]
        self.transport.details["m1"] = GmailReply(200, detail("m1", labels=["INBOX"]))
        reply = self.capability.ask("最近有什么重要邮件")
        self.assertEqual("incomplete", reply.status)
        self.assertEqual([], reply.answer.outcome.result.data["messages"])
        self.assertEqual("page_limit", reply.answer.outcome.result.data["incomplete_reason"])

    def test_header_sanitization_and_detail_failure_no_body(self):
        self.transport.details["m1"] = GmailReply(200, detail("m1", "A\nB\u202eC"))
        reply = self.capability.ask("查看今天邮件")
        self.assertEqual("messages", reply.status)
        self.assertNotIn("\n", reply.answer.messages[0]["subject"])
        self.assertNotIn("\u202e", reply.answer.messages[0]["subject"])
        self.assertNotIn("body", json.dumps(reply.answer.outcome.result.to_dict()))


if __name__ == "__main__":
    unittest.main()
