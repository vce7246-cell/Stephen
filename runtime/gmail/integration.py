"""User-facing Gmail read composition; no OAuth or notification integration."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from runtime.core.clock import utc_now
from runtime.gmail.skill import GmailReadAnswer, GmailReadContext, GmailReadSkill
from runtime.tool_adapters import (AdapterDescriptor, ExternalToolExecutor,
                                   GrantDecision, ToolAdapterRegistry)
from runtime.tool_adapters.google_gmail import (GMAIL_BINDING, GmailTransportError, GoogleGmailProvider,
                                                GoogleGmailReadSemanticAdapter)


@dataclass(frozen=True)
class GmailConnection:
    user_ref: str
    account_ref: str
    mailbox_ref: str
    grant_ref: str
    client_binding_ref: str
    timezone: str
    credential_ref: str | None


class GmailGrantChecker:
    """Exact binding plus an existing, current Grant check supplied by the host."""

    def __init__(self, connection: GmailConnection, active_for):
        self.connection, self.active_for = connection, active_for

    def check(self, invocation, binding):
        call, c = invocation.tool_call, self.connection
        allowed = (binding.binding_id == GMAIL_BINDING and c.credential_ref is not None
                   and call.authorization_context == {"user_ref": c.user_ref,
                                                      "grant_id": c.grant_ref}
                   and call.scope["resources"] == [c.account_ref, c.mailbox_ref]
                   and call.arguments.get("account_ref") == c.account_ref
                   and call.arguments.get("mailbox_ref") == c.mailbox_ref
                   and self.active_for(c.grant_ref, c.user_ref, c.account_ref, c.mailbox_ref))
        return GrantDecision(allowed, binding.binding_id if allowed else None,
                             c.credential_ref if allowed else None)


@dataclass(frozen=True)
class GmailUserReply:
    text: str
    status: str
    answer: GmailReadAnswer | None = None


class GmailCapability:
    def __init__(self, broker, transport, connection: GmailConnection,
                 grant_checker: GmailGrantChecker, clock=utc_now):
        if grant_checker.connection != connection:
            raise ValueError("Gmail Grant binding differs")
        self.broker, self.transport, self.connection, self.clock = broker, transport, connection, clock
        provider = GoogleGmailProvider(
            broker, transport, {(connection.account_ref, connection.mailbox_ref): True},
            user_ref=connection.user_ref, grant_ref=connection.grant_ref,
            client_binding_ref=connection.client_binding_ref)
        registry = ToolAdapterRegistry()
        registry.register(AdapterDescriptor(
            "gmail.read", "gmail-read", ("1.0",), GMAIL_BINDING, "1.0",
            ("read-external",), True), GoogleGmailReadSemanticAdapter(), provider)
        self.skill = GmailReadSkill(ExternalToolExecutor(registry, grant_checker))

    def matches(self, text: str) -> bool:
        request = self.skill.without_negated_details(self.skill.without_subject(text))
        return (self.skill.intent(text) is not None
                and not ("邮件" in request and any(word in request for word in
                                                   ("正文", "内容", "全文", "原文"))))

    def ask(self, text: str) -> GmailUserReply:
        request = self.skill.without_negated_details(self.skill.without_subject(text))
        if "邮件" in request and any(word in request for word in ("正文", "内容", "全文", "原文")):
            return GmailUserReply("读取邮件正文须明确指定单封邮件并逐次确认。", "denied")
        selection = self.skill.intent(text)
        if selection is None:
            return GmailUserReply("请说明要查询的日期、未读邮件或发件人。", "unsupported")
        subject_requested = self.skill.subject_requested(text)
        subject = self.skill.subject_filter(text) if subject_requested else None
        if subject_requested and not subject:
            return GmailUserReply("请提供要查找的邮件主题关键词。", "needs_input")
        sender_requested = any(token in self.skill.without_display_fields(
                               self.skill.without_subject(text))
                               for token in ("来自", "发件人", "发来"))
        sender = self.skill.sender_filter(text) if sender_requested else None
        if sender_requested and not sender:
            return GmailUserReply("请提供明确的发件人姓名或邮箱地址。", "needs_input")
        c = self.connection
        if not c.credential_ref:
            return GmailUserReply("Gmail 未连接，请先完成只读授权。", "authorization_required")
        metadata = self.broker.describe(c.credential_ref)
        if metadata is None or metadata.status != "active":
            return GmailUserReply("Gmail 授权已失效，请重新连接。", "authorization_required")
        zone = ZoneInfo(c.timezone)
        now = self.clock().astimezone(zone)
        try:
            requested_date = self.skill.requested_date(text, now.date())
        except ValueError:
            return GmailUserReply("日期无效，请检查后重试。", "unsupported")
        try:
            recent_days = self.skill.recent_days(text)
        except ValueError:
            return GmailUserReply("一次最多查询最近 7 天的邮件，请缩小范围。", "unsupported")
        if requested_date is not None and recent_days is not None and "怎么只" in text:
            requested, mistaken = text.split("怎么只", 1)
            if self.skill.recent_days(requested) and self.skill.requested_date(
                    mistaken, now.date()) is not None:
                requested_date = None
            elif (self.skill.requested_date(requested, now.date()) is not None
                  and self.skill.recent_days(mistaken)):
                recent_days = None
        groups = None
        if requested_date is not None and recent_days is not None:
            day_start = datetime.combine(requested_date, time.min, zone)
            day_end = datetime.combine(requested_date + timedelta(days=1), time.min, zone)
            recent_start = now - timedelta(days=recent_days)
            start, end = min(day_start, recent_start), max(day_end, now)
            if end - start > timedelta(days=7):
                return GmailUserReply("两个时间范围合计超过 7 天，请分开询问。", "unsupported")
            suffix = f"来自 {sender}" if sender else ""
            if subject:
                suffix += f"主题含「{subject}」"
            groups = ((f"{requested_date.isoformat()}{suffix}的邮件", day_start, day_end),
                      (f"最近 {recent_days} 天{suffix}的邮件", recent_start, now))
            label = "这两个时间范围"
        elif requested_date is not None:
            start = datetime.combine(requested_date, time.min, zone)
            end = datetime.combine(requested_date + timedelta(days=1), time.min, zone)
            label = requested_date.isoformat()
            if sender:
                label += f"来自 {sender}"
            if subject:
                label += f"主题含「{subject}」"
        elif recent_days is not None:
            start, end = now - timedelta(days=recent_days), now
            label = f"最近 {recent_days} 天"
            if sender:
                label += f"来自 {sender}"
            if selection == "unread":
                label += "未读"
            elif selection == "important":
                label += "重要"
            if subject:
                label += f"主题含「{subject}」"
        elif selection == "inbox":
            start = datetime.combine(now.date(), time.min, zone)
            end = datetime.combine(now.date() + timedelta(days=1), time.min, zone)
            label = now.date().isoformat()
        elif selection in {"important", "sender", "attachment", "subject"}:
            start, end = now - timedelta(days=7), now
            label = f"最近 7 天来自 {sender}" if selection == "sender" else "最近 7 天"
            if subject:
                label += f"主题含「{subject}」"
        else:
            start, end = now - timedelta(days=7), now
            label = "最近 7 天未读"
        context = GmailReadContext(c.account_ref, c.mailbox_ref, c.user_ref, c.grant_ref,
                                   f"interactive:{uuid4()}", f"interactive:{uuid4()}",
                                   "gmail-agent", str(uuid4()))
        answer = self.skill.read(text, start, end, zone.key, context)
        return GmailUserReply(self._message(answer, label, groups,
                                          self.skill.attachment_request(text)),
                              answer.status, answer)

    @staticmethod
    def _mail_lines(messages: tuple[dict, ...], budget: int) -> list[str]:
        lines = []
        for message in messages[:10]:
            line = (f"{len(lines) + 1}. "
                    f"{datetime.fromisoformat(message['received_at']).strftime('%m-%d %H:%M')} "
                    f"{message['sender_display']}：{message['subject']}")
            if len("\n".join((*lines, line)).encode("utf-8")) > budget:
                break
            lines.append(line)
        if len(messages) > len(lines):
            lines.append(f"另有 {len(messages) - len(lines)} 封未逐项列出。")
        return lines

    @staticmethod
    def _attachment_lines(messages: tuple[dict, ...], budget: int) -> list[str]:
        entries = [(message, filename) for message in messages
                   for filename in message["attachment_filenames"]]
        lines = []
        for message, filename in entries[:10]:
            line = (f"{len(lines) + 1}. {filename}｜"
                    f"{datetime.fromisoformat(message['received_at']).strftime('%m-%d %H:%M')} "
                    f"{message['sender_display']}：{message['subject']}")
            if len(line.encode("utf-8")) > budget:
                line = f"{len(lines) + 1}. {filename}"
            if len("\n".join((*lines, line)).encode("utf-8")) > budget:
                break
            lines.append(line)
        if len(entries) > len(lines):
            lines.append(f"另有 {len(entries) - len(lines)} 个文件名未逐项列出。")
        return lines

    @staticmethod
    def _message(answer: GmailReadAnswer, label: str, groups=None,
                 attachments: bool = False) -> str:
        if answer.status not in {"messages", "empty", "incomplete"}:
            code = (answer.outcome.result.error or {}).get("code")
            if code in {"credential_inactive", "credential_expired", "reauth_required",
                        "credential_unavailable", "unknown_credential"}:
                return "Gmail 授权已失效，请重新连接。"
            if code == "insufficient_scope":
                return "Gmail 只读授权范围不足，请重新授权。"
            if code == "grant_denied":
                return "邮件读取权限未获批准或已撤销。"
            diagnostic = code if code in GmailTransportError.CODES or code in {
                "binding_mismatch", "provider_unavailable", "provider_unverified",
                "provider_quota", "detail_failure", "invalid_mapping",
                "invalid_effect_evidence", "provider_bad_request", "provider_not_found",
                "provider_server_error", "provider_http_error", "transport_unavailable",
                "oauth_endpoint_unavailable", "refresh_failed",
            } else "unclassified"
            return f"暂时无法读取 Gmail，无法判断邮件列表。（诊断码：{diagnostic}）"
        if groups is not None:
            sections = []
            for index, (heading, start, end) in enumerate(groups):
                messages = tuple(message for message in answer.messages
                                 if start <= datetime.fromisoformat(message["received_at"]) < end)
                if not messages:
                    sections.append(f"{heading}：" + (
                        ("未找到带文件的邮件。" if attachments else "未找到邮件。")
                        if answer.complete else "尚未获取到可靠邮件详情。"))
                else:
                    overlap = ("，与上组重叠会重复" if index and
                               start < groups[0][2] and groups[0][1] < end else "")
                    lines = (GmailCapability._attachment_lines(messages, 750) if attachments
                             else GmailCapability._mail_lines(messages, 750))
                    sections.append(f"{heading}（{len(messages)} 封{overlap}）：\n" +
                                    "\n".join(lines))
            prefix = ("邮件数据不完整，不能认定任一范围为空。\n\n"
                      if answer.status == "incomplete" else "")
            return prefix + "\n\n".join(sections)
        if answer.status == "empty":
            if attachments:
                checked = answer.outcome.result.data["candidates_checked"]
                return (f"{label}收件箱没有邮件，因此没有可列出的附件文件名。"
                        if checked == 0 else
                        f"{label}检查 {checked} 封候选邮件，未找到附件文件名。")
            return f"{label}未找到邮件。"
        lines = (GmailCapability._attachment_lines(answer.messages, 1700) if attachments
                 else GmailCapability._mail_lines(answer.messages, 1700))
        if answer.status == "incomplete":
            return f"{label}邮件数据不完整，不能认定收件箱为空。" + (
                "\n已获取：\n" + "\n".join(lines) if answer.messages
                else "尚未获取到可靠邮件详情。")
        return f"{label}的邮件（{len(answer.messages)} 封）：\n" + "\n".join(lines)
