"""User-facing calendar read and one reviewed daily briefing Agent Gateway."""

import json
from dataclasses import dataclass, replace
import re
from datetime import date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from runtime.calendar.skill import CalendarReadAnswer, CalendarReadContext, CalendarReadSkill
from runtime.core.contracts_v1 import (
    AgentInvocationV1, AgentOutcomeV1, NotificationProposalV1, VERSION,
)
from runtime.credentials.calendar_transport import BrokerAuthorizedCalendarRead
from runtime.core.clock import utc_now
from runtime.database.repositories import Repository
from runtime.tool_adapters import (
    AdapterDescriptor, ExternalToolExecutor, GrantDecision, ToolAdapterRegistry,
)
from runtime.tool_adapters.calendar_brokered import CALENDAR_READ_SCOPE
from runtime.tool_adapters.calendar_mock import calendar_window


_EXPLICIT_DAY = re.compile(
    r"(?<!\d)(?P<year>\d{4})[年./-]\s*(?P<month>\d{1,2})[月./-]\s*"
    r"(?P<day>\d{1,2})(?:日|号)?(?!\d)")
_PARTIAL_DATE = re.compile(
    r"(?<!\d)\d{4}[年./-]\d{1,2}|(?<!\d)\d{1,2}[月./-]\d{1,2}")
_UNSUPPORTED_DAY = re.compile(
    r"后天|大后天|昨天|前天|下周|本周|上周|(?:周|星期)[一二三四五六日天]")
from runtime.tool_adapters.google_calendar import (
    GOOGLE_BINDING, GoogleCalendarHTTPTransport, GoogleCalendarProvider,
    GoogleCalendarReadSemanticAdapter,
)
from runtime.workflows.definitions import CALENDAR_BRIEFING_ID, CALENDAR_BRIEFING_VERSION


@dataclass(frozen=True)
class CalendarConnection:
    user_ref: str
    account_ref: str
    calendar_ref: str
    google_calendar_id: str
    grant_ref: str
    client_binding_ref: str
    timezone: str
    credential_ref: str | None


class CalendarGrantChecker:
    """Use an existing confirmed Grant with explicit account/calendar scope."""

    def __init__(self, repository: Repository, connection: CalendarConnection, clock=utc_now):
        self.repository, self.connection, self.clock = repository, connection, clock

    def active_for(self, grant_ref: str, user_ref: str, account_ref: str,
                   calendar_ref: str) -> bool:
        c = self.connection
        if (grant_ref, user_ref, account_ref, calendar_ref) != (
                c.grant_ref, c.user_ref, c.account_ref, c.calendar_ref):
            return False
        grant = self.repository.one("automation_grants", "grant_id", grant_ref)
        if grant is None or grant["user_ref"] != user_ref:
            return False
        try:
            scope = json.loads(grant["scope_json"])
        except (TypeError, ValueError):
            return False
        return (isinstance(scope, dict)
                and scope.get("accounts") == [account_ref]
                and scope.get("calendars") == [calendar_ref]
                and self.repository.valid_grant(grant_ref, CALENDAR_BRIEFING_ID, self.clock()))

    def check(self, invocation, binding) -> GrantDecision:
        call, c = invocation.tool_call, self.connection
        try:
            calendar_window(call.arguments)
        except (TypeError, ValueError):
            return GrantDecision(False)
        allowed = (binding.binding_id == GOOGLE_BINDING
                   and c.credential_ref is not None
                   and call.authorization_context == {"user_ref": c.user_ref,
                                                      "grant_id": c.grant_ref}
                   and call.scope["resources"] == [c.account_ref, c.calendar_ref]
                   and call.arguments["account_ref"] == c.account_ref
                   and call.arguments["calendar_ref"] == c.calendar_ref
                   and self.active_for(c.grant_ref, c.user_ref, c.account_ref, c.calendar_ref))
        return GrantDecision(allowed, binding.binding_id if allowed else None,
                             c.credential_ref if allowed else None)


@dataclass(frozen=True)
class CalendarUserReply:
    text: str
    status: str
    answer: CalendarReadAnswer | None = None


class CalendarCapability:
    """Compose existing Skill, Registry, Provider, lease and Grant for one binding."""

    def __init__(self, broker, secret_store,
                 connection: CalendarConnection, grant_checker: CalendarGrantChecker,
                 clock=utc_now):
        if (replace(grant_checker.connection, credential_ref=connection.credential_ref)
                != connection
                or broker.client_binding_ref != connection.client_binding_ref):
            raise ValueError("calendar connection and Grant binding differ")
        self.broker, self.connection, self.grant_checker, self.clock = (
            broker, connection, grant_checker, clock)
        bindings = {(connection.account_ref, connection.calendar_ref):
                    connection.google_calendar_id}
        gateway = BrokerAuthorizedCalendarRead(broker, secret_store, bindings)
        provider = GoogleCalendarProvider(
            broker, GoogleCalendarHTTPTransport(gateway), bindings,
            user_ref=connection.user_ref, grant_ref=connection.grant_ref,
            client_binding_ref=connection.client_binding_ref)
        registry = ToolAdapterRegistry()
        registry.register(AdapterDescriptor(
            "calendar.read", "calendar-read", ("1.0",), GOOGLE_BINDING,
            "1.0", ("read-external",), True),
            GoogleCalendarReadSemanticAdapter(), provider)
        self.skill = CalendarReadSkill(ExternalToolExecutor(registry, grant_checker))

    def _connection_message(self) -> str | None:
        c = self.connection
        if not c.credential_ref:
            return "Google Calendar 未连接，请先完成授权。"
        metadata = self.broker.describe(c.credential_ref)
        if metadata is None:
            return "Google Calendar 未连接，请先完成授权。"
        if metadata.status != "active":
            return "Google Calendar 授权已失效，请重新授权。"
        if (metadata.provider, metadata.provider_binding_ref,
                metadata.local_user_ref, metadata.account_ref, metadata.client_binding_ref) != (
                "google", GOOGLE_BINDING, c.user_ref, c.account_ref, c.client_binding_ref):
            return "Google Calendar 账号绑定不匹配，请重新连接。"
        if CALENDAR_READ_SCOPE not in metadata.granted_scopes:
            return "Google Calendar 授权范围不足，请重新授权只读日历权限。"
        if metadata.access_expires_at is None:
            return "Google Calendar 凭据已过期，请重新授权。"
        if not self.grant_checker.active_for(c.grant_ref, c.user_ref,
                                             c.account_ref, c.calendar_ref):
            return "日历读取权限未获批准或已撤销。"
        return None

    def ask(self, text: str, *, workflow_run_id: str | None = None,
            agent_invocation_id: str | None = None,
            workflow_step_key: str = "calendar-read",
            call_id: str | None = None) -> CalendarUserReply:
        if not self.skill.matches_intent(text):
            raise ValueError("not a calendar request")
        connection_error = self._connection_message()
        if connection_error:
            return CalendarUserReply(connection_error, "authorization_required")
        zone = ZoneInfo(self.connection.timezone)
        day = self.clock().astimezone(zone).date()
        dates = list(_EXPLICIT_DAY.finditer(text))
        if dates:
            if _PARTIAL_DATE.search(_EXPLICIT_DAY.sub("", text)):
                return CalendarUserReply("请指定一个完整且明确的查询日期。", "needs_input")
            try:
                requested = {date(int(match["year"]), int(match["month"]),
                                  int(match["day"])) for match in dates}
            except ValueError:
                return CalendarUserReply("日期无效，请提供完整且有效的日期。", "needs_input")
            if len(requested) != 1:
                return CalendarUserReply("请指定一个明确的查询日期。", "needs_input")
            day = requested.pop()
        elif _PARTIAL_DATE.search(text) or _UNSUPPORTED_DAY.search(text):
            return CalendarUserReply("请提供完整日期，例如 2026年10月13日。", "needs_input")
        elif ("今天" in text or "today" in text.casefold()) and (
                "明天" in text or "tomorrow" in text.casefold()):
            return CalendarUserReply("请指定查询日期：今天还是明天。", "needs_input")
        elif "明天" in text or "tomorrow" in text.casefold():
            day += timedelta(days=1)
        start = datetime.combine(day, time.min, zone)
        end = datetime.combine(day + timedelta(days=1), time.min, zone)
        context = CalendarReadContext(
            self.connection.account_ref, self.connection.calendar_ref,
            self.connection.user_ref, self.connection.grant_ref,
            workflow_run_id or f"interactive:{uuid4()}",
            agent_invocation_id or f"interactive:{uuid4()}",
            workflow_step_key, call_id or str(uuid4()))
        answer = self.skill.read(text, start, end, zone.key, context)
        return CalendarUserReply(self._message(answer, day.isoformat()), answer.status, answer)

    @staticmethod
    def _message(answer: CalendarReadAnswer, day: str) -> str:
        if answer.status not in {"events", "empty", "incomplete"}:
            code = answer.outcome.result.error or {}
            if code.get("code") in {"credential_inactive", "credential_expired",
                                    "reauth_required", "credential_unavailable"}:
                return "Google Calendar 授权已失效，请重新授权。"
            if code.get("code") == "insufficient_scope":
                return "Google Calendar 授权范围不足，请重新授权只读日历权限。"
            if code.get("code") == "grant_denied":
                return "日历读取权限未获批准或已撤销。"
            return "暂时无法读取 Google Calendar，不能据此判断是否空闲。"
        if answer.status == "empty":
            return f"{day} 未找到日程安排。"
        lines = []
        for event in answer.events[:10]:
            start = event["start"]
            when = ("全天" if "date" in start else
                    datetime.fromisoformat(start["dateTime"]).strftime("%H:%M"))
            fallback = "私人安排" if event.get("data_classification") == "sensitive" else "未命名安排"
            title = " ".join(event.get("title", fallback).split())[:80] or fallback
            lines.append(f"{when} {title}")
        if len(answer.events) > 10:
            lines.append(f"另有 {len(answer.events) - 10} 项安排未逐项列出。")
        if answer.status == "incomplete":
            prefix = f"{day} 日历数据不完整，不能据此判断空闲。"
            return prefix + ("已获取的安排：" + "；".join(lines) if lines else "尚未获取到安排。")
        return f"{day} 的安排：" + "；".join(lines)


class CalendarBriefingGateway:
    """The existing WorkflowRunner invokes this Agent Gateway for the reviewed workflow."""

    def __init__(self, capability: CalendarCapability):
        self.capability = capability

    def invoke(self, request: AgentInvocationV1) -> AgentOutcomeV1:
        request = AgentInvocationV1.from_dict(request.to_dict())
        c = self.capability.connection
        if (request.workflow_id != CALENDAR_BRIEFING_ID
                or request.workflow_version != CALENDAR_BRIEFING_VERSION
                or request.allowed_capabilities != ["calendar-read"]
                or request.authorization_context["user_ref"] != c.user_ref
                or request.authorization_context.get("grant_id") != c.grant_ref):
            raise ValueError("unapproved calendar briefing invocation")
        reply = self.capability.ask(
            "今天有什么安排", workflow_run_id=request.workflow_run_id,
            agent_invocation_id=request.invocation_id,
            workflow_step_key="calendar-agent",
            call_id=f"{request.workflow_run_id}:calendar-read")
        title = reply.text[:119] + "…" if len(reply.text) > 120 else reply.text
        proposal = NotificationProposalV1(
            contract_version=VERSION, source_workflow_run_id=request.workflow_run_id,
            type="calendar-briefing", suggested_priority="normal", source_refs=[],
            meaningful_reason="reviewed daily calendar briefing", safe_summary=title)
        result = reply.answer.outcome.result if reply.answer else None
        return AgentOutcomeV1(
            contract_version=VERSION, invocation_id=request.invocation_id,
            workflow_run_id=request.workflow_run_id, status="completed", meaningful=True,
            result_ref=f"calendar-briefing:{request.workflow_run_id}", summary=title,
            selected_skills=["calendar"] if result else [],
            tool_call_refs=[result.call_id] if result else [],
            observed_effects=result.observed_effects if result else [],
            provenance_refs=result.provenance if result else [],
            proposed_notification=proposal)
