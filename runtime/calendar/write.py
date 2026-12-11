"""Explicit, single-event Calendar writes behind the existing Approval checkpoint."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from runtime.approvals.service import ActionProposal
from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.credentials.calendar_transport import BrokerAuthorizedCalendarWrite
from runtime.credentials.google_oauth import CALENDAR_WRITE_BINDING, CALENDAR_WRITE_SCOPE
from runtime.database.repositories import Repository
from runtime.tool_adapters.base import (AdapterDescriptor, GrantDecision, ProviderRequest,
                                        RuntimeToolInvocationV1)
from runtime.tool_adapters.google_calendar import GoogleCalendarWriteProvider
from runtime.tool_adapters.registry import ToolAdapterRegistry
from runtime.tool_adapters.service import ExternalToolExecutor


WORKFLOW_ID = "interactive-calendar-write"
_CREATE = re.compile(r"^(明天|今天)(上午|下午|晚上)?(\d{1,2})点(?:(\d{1,2})分)?帮我安排(.{1,120}?)[，, ]+(\d{1,3})(小时|分钟)[。.]?$")
_NATURAL_CREATE = re.compile(
    r"^我?(明天|今天|后天)(上午|下午|晚上)?(\d{1,2})[点.．]"
    r"(?:(\d{1,2})分?)?有(?:一个|一场)([^，,。]{1,120})[，,。].*"
    r"(?:安排到日程|创建日程).*$")
_DURATION = re.compile(r"(?:持续|时长|进行)(\d{1,3})(小时|分钟)")
_REMINDER = re.compile(r"提前(\d{1,3})(分钟|小时)提醒我")
_UPDATE = re.compile(r"^把(明天|今天)(上午|下午|晚上)?(\d{1,2})点(?:(\d{1,2})分)?的(.{1,120}?)改到(上午|下午|晚上)?(\d{1,2})点(?:(\d{1,2})分)?[。.]?$")


class CalendarNeedsInput(ValueError):
    """A safe clarification to show before any ApprovalRequest exists."""


def _local(when: str, period: str | None, hour: str, minute: str | None,
           zone: ZoneInfo, clock) -> datetime:
    h, m = int(hour), int(minute or 0)
    if not 0 <= h <= 23 or not 0 <= m <= 59:
        raise CalendarNeedsInput("请给出有效的日期和时间，并完整重述日程请求。")
    if period:
        if not 1 <= h <= 12:
            raise CalendarNeedsInput("请给出明确的上午或下午时间，并完整重述日程请求。")
        if period in {"下午", "晚上"} and h < 12:
            h += 12
        if period == "上午" and h == 12:
            h = 0
    day = clock().astimezone(zone).date() + timedelta(days={"今天": 0, "明天": 1, "后天": 2}[when])
    return datetime(day.year, day.month, day.day, h, m, tzinfo=zone)


@dataclass(frozen=True)
class CalendarWriteConnection:
    user_ref: str
    account_ref: str
    calendar_ref: str
    google_calendar_id: str
    grant_ref: str
    client_binding_ref: str
    timezone: str
    credential_ref: str


class CalendarWriteGrantChecker:
    def __init__(self, repository: Repository, connection: CalendarWriteConnection, clock):
        self.repository, self.connection, self.clock = repository, connection, clock

    def active_for(self, grant_ref, user_ref, account_ref, calendar_ref):
        c = self.connection
        if (grant_ref, user_ref, account_ref, calendar_ref) != (
                c.grant_ref, c.user_ref, c.account_ref, c.calendar_ref):
            return False
        row = self.repository.one("automation_grants", "grant_id", grant_ref)
        if row is None or row["user_ref"] != user_ref:
            return False
        try:
            scope = json.loads(row["scope_json"])
            channels = json.loads(row["notification_scope_json"])
        except (ValueError, TypeError):
            return False
        return (scope == {"version": 1,
                          "capabilities": ["calendar-create", "calendar-update"],
                          "accounts": [account_ref], "calendars": [calendar_ref]}
                and channels == {"version": 1, "channels": []}
                and self.repository.valid_grant(grant_ref, WORKFLOW_ID, self.clock()))

    def check(self, invocation, binding):
        call, c = invocation.tool_call, self.connection
        allowed = (binding.binding_id == CALENDAR_WRITE_BINDING
                   and call.authorization_context == {"user_ref": c.user_ref,
                                                      "grant_id": c.grant_ref}
                   and call.scope == {"resources": [c.account_ref, c.calendar_ref]}
                   and call.arguments.get("account_ref") == c.account_ref
                   and call.arguments.get("calendar_ref") == c.calendar_ref
                   and self.active_for(c.grant_ref, c.user_ref, c.account_ref, c.calendar_ref))
        return GrantDecision(allowed, binding.binding_id if allowed else None,
                             c.credential_ref if allowed else None)


class CalendarWriteSemantic:
    def prepare(self, call, authorization, binding, idempotency_key):
        args = call.arguments
        common = {"account_ref", "calendar_ref", "title", "start_time",
                  "end_time", "timezone"}
        expected = common if call.tool_id == "calendar.create" else common | {"event_id", "etag"}
        if call.tool_id == "calendar.create" and "reminder_at" in args:
            expected = expected | {"reminder_at"}
        if (binding.binding_id != CALENDAR_WRITE_BINDING or set(args) != expected
                or not authorization.credential_ref
                or not isinstance(args["title"], str) or not 1 <= len(args["title"]) <= 120
                or not isinstance(args["timezone"], str)):
            raise ValueError("invalid Calendar write arguments")
        zone = ZoneInfo(args["timezone"])
        start, end = datetime.fromisoformat(args["start_time"]), datetime.fromisoformat(args["end_time"])
        if (start.tzinfo is None or end.tzinfo is None or not start < end
                or end - start > timedelta(hours=24)
                or start.utcoffset() != start.astimezone(zone).utcoffset()
                or end.utcoffset() != end.astimezone(zone).utcoffset()):
            raise ValueError("invalid Calendar event time")
        if "reminder_at" in args:
            reminder_at = datetime.fromisoformat(args["reminder_at"])
            if (reminder_at.tzinfo is None or not reminder_at < start
                    or reminder_at.utcoffset() != reminder_at.astimezone(zone).utcoffset()):
                raise ValueError("invalid reminder time")
        if call.tool_id == "calendar.update" and (
                not isinstance(args["event_id"], str) or not args["event_id"]
                or not isinstance(args["etag"], str) or not args["etag"]):
            raise ValueError("unresolved Calendar event")
        return ProviderRequest(
            binding.binding_id, call.call_id, idempotency_key,
            (args["account_ref"], args["calendar_ref"]),
            {"operation": "insert" if call.tool_id == "calendar.create" else "patch", **args},
            authorization.credential_ref)

    def normalize(self, call, response):
        return ToolResultV1(
            VERSION, call.call_id, call.tool_id, response.status, response.payload,
            list(response.observed_effects), list(response.changed_resources),
            list(response.provenance), {"provider": "google-calendar"},
            {"code": response.error_code or "calendar_write_error"}
            if response.status in {"error", "denied"} else None)


class CalendarWriteCapability:
    skill = "calendar-write"
    tool_version = "1.0"

    def __init__(self, broker, secret_store, repository: Repository,
                 connection: CalendarWriteConnection, *, tool_id: str,
                 read_capability=None, clock=None, transport=None, task_capability=None,
                 disable_default_reminders: bool = False):
        from runtime.core.clock import utc_now
        if tool_id not in {"calendar.create", "calendar.update"}:
            raise ValueError("unsupported Calendar action")
        self.tool_id, self.capability = tool_id, tool_id.replace(".", "-")
        self.user_ref, self.grant_id, self.connection = connection.user_ref, connection.grant_ref, connection
        self.clock, self.read_capability = clock or utc_now, read_capability
        self.task_capability = task_capability
        self.grants = CalendarWriteGrantChecker(repository, connection, self.clock)
        bindings = {(connection.account_ref, connection.calendar_ref): connection.google_calendar_id}
        transport = transport or BrokerAuthorizedCalendarWrite(
            broker, secret_store, bindings, disable_default_reminders=disable_default_reminders)
        provider = GoogleCalendarWriteProvider(
            broker, transport, bindings, user_ref=connection.user_ref,
            grant_ref=connection.grant_ref, client_binding_ref=connection.client_binding_ref)
        self.registry = ToolAdapterRegistry()
        self.registry.register(AdapterDescriptor(
            tool_id, self.capability, ("1.0",), CALENDAR_WRITE_BINDING, "1.0",
            ("write-external",), False), CalendarWriteSemantic(), provider)
        self.executor = ExternalToolExecutor(self.registry, self.grants)

    def matches(self, text):
        if not isinstance(text, str):
            return False
        return ("帮我安排" in text or "安排到日程" in text or "创建日程" in text) if self.tool_id == "calendar.create" else (
            text.startswith("把") and "改到" in text)

    def propose(self, text):
        zone = ZoneInfo(self.connection.timezone)
        if self.tool_id == "calendar.create":
            m = _CREATE.fullmatch(text.strip())
            natural = _NATURAL_CREATE.fullmatch(text.strip().rstrip("。")) if not m else None
            if not m and not natural:
                raise CalendarNeedsInput("请提供明确日期、开始时间、标题和时长，并完整重述日程请求。")
            match = m or natural
            start = _local(match[1], match[2], match[3], match[4], zone, self.clock)
            if start <= self.clock().astimezone(zone):
                raise CalendarNeedsInput("开始时间已经过去，请提供未来时间并完整重述请求。")
            duration_match = _DURATION.search(text) if natural else None
            if natural and not duration_match:
                raise CalendarNeedsInput("请说明活动持续多久，并完整重述请求，例如“持续1小时”。")
            amount, unit = (duration_match[1], duration_match[2]) if natural else (m[6], m[7])
            duration = timedelta(hours=int(amount)) if unit == "小时" else timedelta(minutes=int(amount))
            if not timedelta(0) < duration <= timedelta(hours=24):
                raise CalendarNeedsInput("请提供不超过 24 小时的明确时长，并完整重述请求。")
            title = (natural[5].strip().removesuffix("活动") if natural else
                     re.sub(r"^(一个|一场)", "", m[5].strip()))
            end = start + duration
            if not title:
                raise CalendarNeedsInput("请提供日程标题，并完整重述请求。")
            args = self._args(title, start, end)
            summary = f"准备创建日程：{title}，{start:%Y-%m-%d %H:%M}–{end:%H:%M}（{zone.key}）"
            if "提醒我" in text:
                reminder = _REMINDER.search(text)
                if not reminder:
                    raise CalendarNeedsInput("请说明提前多久提醒，并完整重述请求，例如“提前15分钟提醒我”。")
                lead = timedelta(hours=int(reminder[1])) if reminder[2] == "小时" else timedelta(minutes=int(reminder[1]))
                reminder_at = start - lead
                if not timedelta(0) < lead <= timedelta(hours=24) or reminder_at <= self.clock().astimezone(zone):
                    raise CalendarNeedsInput("提醒时间无效或已经过去，请说明未来的提醒时间并完整重述请求。")
                if self.task_capability is None:
                    raise CalendarNeedsInput("企业微信主动提醒尚未启用，未创建日程或提醒。")
                if not self._reminder_authorized(reminder_at):
                    raise CalendarNeedsInput("企业微信提醒授权在提醒时间前已失效；请先续期，再完整重述请求。")
                args["reminder_at"] = reminder_at.isoformat()
                summary += f"\n企业微信提醒：{reminder_at:%Y-%m-%d %H:%M}（提前{reminder[1]}{reminder[2]}）"
        else:
            m = _UPDATE.fullmatch(text.strip())
            if not m:
                raise CalendarNeedsInput("请给出原日期时间、标题和新时间，并完整重述修改请求。")
            old = _local(m[1], m[2], m[3], m[4], zone, self.clock)
            period = m[6] or m[2]
            new = _local(m[1], period, m[7], m[8], zone, self.clock)
            if self.read_capability is None:
                raise CalendarNeedsInput("需要先连接日历只读权限以定位原日程。")
            reply = self.read_capability.ask(m[1] + "日历安排")
            if reply.answer is None or not reply.answer.complete:
                raise CalendarNeedsInput("日历读取结果不完整，无法安全定位待修改日程。")
            matches = [event for event in reply.answer.events
                       if event.get("title") == m[5].strip()
                       and "dateTime" in event["start"]
                       and datetime.fromisoformat(event["start"]["dateTime"]) == old
                       and event.get("status") == "confirmed"
                       and not event.get("recurring_instance_ref")]
            if len(matches) != 1:
                raise CalendarNeedsInput("未能唯一定位原日程；请提供更明确的标题和原时间。")
            event = matches[0]
            if not event.get("event_id") or not event.get("etag"):
                raise CalendarNeedsInput("日程缺少安全更新所需标识，请重新查询后再试。")
            duration = (datetime.fromisoformat(event["end"]["dateTime"]) - old)
            end = new + duration
            args = self._args(m[5].strip(), new, end)
            args.update({"event_id": event["event_id"], "etag": event["etag"]})
            summary = f"准备修改日程：{m[5].strip()}，{old:%Y-%m-%d %H:%M} → {new:%Y-%m-%d %H:%M}（{zone.key}）"
        return ActionProposal(self.tool_id, args, summary)

    def _args(self, title, start, end):
        c = self.connection
        return {"account_ref": c.account_ref, "calendar_ref": c.calendar_ref,
                "title": title, "start_time": start.isoformat(),
                "end_time": end.isoformat(), "timezone": c.timezone}

    def authorized(self, proposal):
        return (proposal.action_name == self.tool_id
                and self.grants.active_for(self.grant_id, self.user_ref,
                                           self.connection.account_ref,
                                           self.connection.calendar_ref)
                and ("reminder_at" not in proposal.arguments or
                     self._reminder_authorized(datetime.fromisoformat(
                         proposal.arguments["reminder_at"]))))

    def _reminder_authorized(self, due):
        capability = self.task_capability
        if capability is None or not capability.grant_active():
            return False
        grant = capability.repository.one("automation_grants", "grant_id",
                                          capability.connection.grant_ref)
        return bool(grant and due < datetime.fromisoformat(grant["expires_at"]))

    def post_success(self, proposal):
        if "reminder_at" not in proposal.arguments:
            return "", True
        if not self._reminder_authorized(datetime.fromisoformat(
                proposal.arguments["reminder_at"])):
            return "企业微信提醒未建立：任务授权已失效；不会自动重试。", False
        args = proposal.arguments
        due = datetime.fromisoformat(args["reminder_at"])
        now = self.clock()
        if due <= now:
            return "企业微信提醒未建立：提醒时间已过；不会自动补发。", False
        task, created = self.task_capability.store.create(
            self.user_ref, self.task_capability.connection.grant_ref,
            "参加" + args["title"], due, self.connection.timezone, now)
        if not created and task.grant_id != self.task_capability.connection.grant_ref:
            return "企业微信提醒未建立：相同提醒绑定旧授权；不会自动重试。", False
        if not created:
            schedule = self.task_capability.repository.one(
                "schedules", "schedule_id", f"task:{task.task_id}")
            if not schedule or not schedule["enabled"]:
                return "企业微信提醒未建立：相同提醒已停用；不会自动重试。", False
        return f"企业微信提醒已{'建立' if created else '存在'}：{due:%Y-%m-%d %H:%M}。", True

    def build_invocation(self, proposal, approval_id):
        if not self.authorized(proposal):
            raise PermissionError("Calendar write Grant unavailable")
        c = self.connection
        call = ToolCallV1(
            VERSION, approval_id, self.tool_id, self.skill, "approved Calendar event write",
            dict(proposal.arguments), {"resources": [c.account_ref, c.calendar_ref]},
            "sensitive", "high", ["write-external"],
            {"grant_id": self.grant_id, "user_ref": self.user_ref})
        return RuntimeToolInvocationV1(
            VERSION, f"interactive:{approval_id}", f"interactive:{approval_id}",
            self.skill, approval_id, call)
