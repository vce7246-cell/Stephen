"""Calendar-read intent, ToolCall construction, and result interpretation."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from runtime.core.contracts_v1 import ToolCallV1, VERSION
from runtime.tool_adapters.base import RuntimeToolInvocationV1, RuntimeToolOutcomeV1
from runtime.tool_adapters.service import ExternalToolExecutor


@dataclass(frozen=True)
class CalendarReadContext:
    account_ref: str
    calendar_ref: str
    user_ref: str
    grant_id: str
    workflow_run_id: str
    agent_invocation_id: str
    workflow_step_key: str
    call_id: str


@dataclass(frozen=True)
class CalendarReadAnswer:
    outcome: RuntimeToolOutcomeV1
    status: str
    events: tuple[dict, ...]
    complete: bool
    free_in_calendar: bool | None
    summary: str


class CalendarReadSkill:
    def __init__(self, executor: ExternalToolExecutor) -> None:
        self.executor = executor

    @staticmethod
    def matches_intent(text: str) -> bool:
        if not isinstance(text, str):
            return False
        query = text.casefold()
        return any(term in query for term in (
            "日历", "日程", "会议", "安排", "空闲", "有空",
            "calendar", "schedule", "availability", "meeting conflict",
        ))

    def build_call(self, text: str, start: datetime, end: datetime,
                   display_timezone: str, context: CalendarReadContext) -> ToolCallV1:
        if not self.matches_intent(text):
            raise ValueError("request does not ask for a calendar read")
        if (not isinstance(start, datetime) or not isinstance(end, datetime)
                or start.tzinfo is None or end.tzinfo is None
                or start.utcoffset() is None or end.utcoffset() is None
                or not start < end or end - start > timedelta(days=31)):
            raise ValueError("an explicit offset-aware window of at most 31 days is required")
        try:
            ZoneInfo(display_timezone)
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("IANA display timezone required") from exc
        return ToolCallV1(
            contract_version=VERSION, call_id=context.call_id, tool_id="calendar.read",
            skill="calendar", purpose=text,
            arguments={"account_ref": context.account_ref, "calendar_ref": context.calendar_ref,
                       "window_start": start.isoformat(), "window_end": end.isoformat(),
                       "display_timezone": display_timezone},
            scope={"resources": [context.account_ref, context.calendar_ref]},
            data_classification="internal", decision_impact="low",
            expected_effects=["read-external"],
            authorization_context={"user_ref": context.user_ref, "grant_id": context.grant_id},
        )

    def read(self, text: str, start: datetime, end: datetime, display_timezone: str,
             context: CalendarReadContext) -> CalendarReadAnswer:
        call = self.build_call(text, start, end, display_timezone, context)
        request = RuntimeToolInvocationV1(
            contract_version=VERSION, workflow_run_id=context.workflow_run_id,
            agent_invocation_id=context.agent_invocation_id,
            workflow_step_key=context.workflow_step_key,
            idempotency_key=f"{context.workflow_run_id}:{context.call_id}", tool_call=call,
        )
        outcome = self.executor.invoke(request, capability="calendar-read", tool_version="1.0")
        return self.interpret(outcome)

    @staticmethod
    def interpret(outcome: RuntimeToolOutcomeV1) -> CalendarReadAnswer:
        result = outcome.result
        if result.status not in {"success", "partial"} or not isinstance(result.data, dict):
            return CalendarReadAnswer(outcome, result.status, (), False, None,
                                      "Calendar result unavailable; availability is unknown.")
        data = result.data
        events = data.get("events")
        if not isinstance(events, list):
            return CalendarReadAnswer(outcome, "error", (), False, None,
                                      "Calendar result unavailable; availability is unknown.")
        complete = (result.status == "success" and data.get("complete") is True
                    and outcome.effect_certainty == "no_effect"
                    and outcome.retry_disposition != "requires_review")
        busy = any(isinstance(event, dict) and event.get("busy") is True for event in events)
        free = (not busy) if complete else None
        if not complete:
            summary = "Calendar result incomplete; absence of events does not establish free time."
            status = "incomplete"
        elif busy:
            summary = "Busy events found in the queried calendar and window."
            status = "events"
        elif events:
            summary = "Only non-busy events found in the queried calendar and window."
            status = "events"
        else:
            summary = "No events found in the queried calendar and window."
            status = "empty"
        return CalendarReadAnswer(outcome, status, tuple(events), complete, free, summary)
