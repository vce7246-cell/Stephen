"""Gmail read intent, ToolCall construction and conservative interpretation."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from runtime.core.contracts_v1 import ToolCallV1, VERSION
from runtime.tool_adapters.base import RuntimeToolInvocationV1, RuntimeToolOutcomeV1
from runtime.tool_adapters.service import ExternalToolExecutor


_MAIL_DATE = re.compile(
    r"(?<!\d)(?:(?P<year>\d{4})[年./-])?(?P<month>\d{1,2})[月./-]"
    r"(?P<day>\d{1,2})(?:日|号)?(?!\d)")
_RECENT_DAYS = re.compile(r"(?:最近|近|过去)\s*(?P<count>\d{1,2}|[一二三四五六七八九十])\s*天")
_SUBJECT_PHRASE = re.compile(
    r"(?:主题|标题)\s*(?:包含|含有|含|为|是)\s*[：:]?\s*(?P<value>.+?)"
    r"(?:的(?P<state>未读|重要)?邮件|邮件|[？?。！!，,]|$)")
_NEGATED_DETAILS = re.compile(
    r"(?:不(?:要|必|用|需|想|需要)?|别|无需|禁止)\s*"
    r"(?:(?:读取|查看|获取|下载|打开|读|看)\s*)?(?:邮件(?:的)?\s*)?"
    r"(?:正文|全文|原文|附件(?:文件)?(?:内容)?|内容|文件)"
    r"(?:\s*(?:或|和|及|与|、|/)\s*"
    r"(?:正文|全文|原文|附件(?:文件)?(?:内容)?|内容|文件))*")
_DISPLAY_FIELDS = re.compile(r"发件人\s*(?:和|与|及|、)\s*主题")


@dataclass(frozen=True)
class GmailReadContext:
    account_ref: str
    mailbox_ref: str
    user_ref: str
    grant_ref: str
    workflow_run_id: str
    agent_invocation_id: str
    workflow_step_key: str
    call_id: str


@dataclass(frozen=True)
class GmailReadAnswer:
    outcome: RuntimeToolOutcomeV1
    status: str
    messages: tuple[dict, ...]
    complete: bool


class GmailReadSkill:
    def __init__(self, executor: ExternalToolExecutor):
        self.executor = executor

    @staticmethod
    def intent(text: str) -> str | None:
        if not isinstance(text, str):
            return None
        query = GmailReadSkill.without_subject(text).casefold()
        original = text.casefold()
        if ("邮件" in original or "gmail" in original or "email" in original
                or GmailReadSkill.attachment_request(text)):
            if "未读" in query or "unread" in query:
                return "unread"
            if "来自" in query or "发件人" in query or "发来" in query:
                return "sender"
            if (_MAIL_DATE.search(query) or _RECENT_DAYS.search(query)
                    or any(token in query for token in
                           ("大前天", "前天", "前日", "昨天", "昨日", "yesterday",
                            "day before yesterday"))):
                return "date"
            if "重要" in query or "important" in query:
                return "important"
            if "今天" in query or "今日" in query or "today" in query:
                return "inbox"
            if GmailReadSkill.attachment_request(text):
                return "attachment"
            if GmailReadSkill.subject_requested(text):
                return "subject"
        return None

    @staticmethod
    def subject_requested(text: str) -> bool:
        return re.search(r"(?:主题|标题)\s*(?:包含|含有|含|为|是)", text) is not None

    @staticmethod
    def without_subject(text: str) -> str:
        match = _SUBJECT_PHRASE.search(text)
        if not match:
            return text
        return (text[:match.start()] + (match.group("state") or "") + "邮件"
                + text[match.end():])

    @staticmethod
    def without_negated_details(text: str) -> str:
        return _NEGATED_DETAILS.sub("", text)

    @staticmethod
    def without_display_fields(text: str) -> str:
        return _DISPLAY_FIELDS.sub("", text)

    @staticmethod
    def subject_filter(text: str) -> str | None:
        match = _SUBJECT_PHRASE.search(text)
        if not match:
            return None
        value = match.group("value").strip().strip("\"'“”‘’ ")
        if (not value or value == "的" or len(value) > 80
                or any(ord(char) < 32 or "\u202a" <= char <= "\u202e"
                       or "\u2066" <= char <= "\u2069" for char in value)):
            return None
        return value

    @staticmethod
    def attachment_request(text: str) -> bool:
        query = GmailReadSkill.without_negated_details(
            GmailReadSkill.without_subject(text)).casefold()
        return (any(word in query for word in ("附件", "文件"))
                and any(word in query for word in
                        ("邮件", "gmail", "email", "收到", "发来")))

    @staticmethod
    def recent_days(text: str) -> int | None:
        match = _RECENT_DAYS.search(GmailReadSkill.without_subject(text))
        if not match:
            return None
        count = match.group("count")
        days = int(count) if count.isdigit() else "一二三四五六七八九十".index(count) + 1
        if not 1 <= days <= 7:
            raise ValueError("recent window exceeds seven days")
        return days

    @staticmethod
    def requested_date(text: str, today: date) -> date | None:
        text = GmailReadSkill.without_subject(text)
        match = _MAIL_DATE.search(text)
        if match:
            month, day = int(match.group("month")), int(match.group("day"))
            if match.group("year"):
                return date(int(match.group("year")), month, day)
            for year in range(today.year, max(today.year - 8, 0), -1):
                try:
                    candidate = date(year, month, day)
                except ValueError:
                    continue
                if candidate <= today:
                    return candidate
            raise ValueError("invalid date")
        query = text.casefold()
        for tokens, days in ((("大前天",), 3), (("前天", "前日", "day before yesterday"), 2),
                             (("昨天", "昨日", "yesterday"), 1),
                             (("今天", "今日", "today"), 0)):
            if any(token in query for token in tokens):
                return today - timedelta(days=days)
        return None

    @staticmethod
    def sender_filter(text: str) -> str | None:
        text = GmailReadSkill.without_display_fields(GmailReadSkill.without_subject(text))
        match = re.search(
            r"(?:来自|发件人)\s*[：:]?\s*(.+?)(?:的)?(?:未读|重要)?(?:附件|文件)?(?:邮件|信)?[？?。！!，,]?$|(.+?)\s*发来的邮件[？?。！!，,]?$",
            text)
        if not match:
            return None
        sender = (match.group(1) or match.group(2)).strip().strip("\"'“”‘’ ")
        if not sender or len(sender) > 120 or any(ord(char) < 32 for char in sender):
            return None
        return sender

    def build_call(self, text: str, start: datetime, end: datetime,
                   display_timezone: str, context: GmailReadContext) -> ToolCallV1:
        selection = self.intent(text)
        if selection is None:
            raise ValueError("unsupported Gmail read intent")
        if (not isinstance(start, datetime) or not isinstance(end, datetime)
                or start.tzinfo is None or end.tzinfo is None
                or start.utcoffset() is None or end.utcoffset() is None
                or not start < end or end - start > timedelta(days=7)):
            raise ValueError("explicit offset-aware window of at most seven days required")
        ZoneInfo(display_timezone)
        return ToolCallV1(
            contract_version=VERSION, call_id=context.call_id, tool_id="gmail.read",
            skill="gmail", purpose=text,
            arguments={"account_ref": context.account_ref, "mailbox_ref": context.mailbox_ref,
                       "window_start": start.isoformat(), "window_end": end.isoformat(),
                       "display_timezone": display_timezone, "selection": selection,
                       "sender_filter": self.sender_filter(text),
                       "subject_filter": self.subject_filter(text),
                       "include_attachments": self.attachment_request(text),
                       "max_results": 50},
            scope={"resources": [context.account_ref, context.mailbox_ref]},
            data_classification="sensitive", decision_impact="low",
            expected_effects=["read-external"],
            authorization_context={"user_ref": context.user_ref,
                                   "grant_id": context.grant_ref},
        )

    def read(self, text: str, start: datetime, end: datetime, display_timezone: str,
             context: GmailReadContext) -> GmailReadAnswer:
        call = self.build_call(text, start, end, display_timezone, context)
        invocation = RuntimeToolInvocationV1(
            VERSION, context.workflow_run_id, context.agent_invocation_id,
            context.workflow_step_key, f"{context.workflow_run_id}:{context.call_id}", call)
        return self.interpret(self.executor.invoke(invocation, capability="gmail-read",
                                                   tool_version="1.0"))

    @staticmethod
    def interpret(outcome: RuntimeToolOutcomeV1) -> GmailReadAnswer:
        result = outcome.result
        if result.status not in {"success", "partial"} or not isinstance(result.data, dict):
            return GmailReadAnswer(outcome, result.status, (), False)
        data = result.data
        if not isinstance(data.get("messages"), list):
            return GmailReadAnswer(outcome, "error", (), False)
        complete = (result.status == "success" and data.get("complete") is True
                    and outcome.effect_certainty == "no_effect"
                    and outcome.retry_disposition != "requires_review")
        return GmailReadAnswer(outcome, "messages" if complete and data["messages"] else
                               "empty" if complete else "incomplete",
                               tuple(data["messages"]), complete)
