"""Explicit in-memory Grant check for calendar mock tests only."""

from datetime import datetime

from runtime.tool_adapters.base import AdapterDescriptor, GrantDecision, RuntimeToolInvocationV1
from runtime.tool_adapters.calendar_mock import calendar_window


class MockCalendarGrantChecker:
    def __init__(self, *, user_ref: str, grant_id: str, account_ref: str,
                 calendar_ref: str, window_start: datetime, window_end: datetime) -> None:
        if (window_start.tzinfo is None or window_end.tzinfo is None
                or not window_start < window_end):
            raise ValueError("an authorized, offset-aware grant window is required")
        self.user_ref = user_ref
        self.grant_id = grant_id
        self.account_ref = account_ref
        self.calendar_ref = calendar_ref
        self.window_start = window_start
        self.window_end = window_end
        self.active = True
        self.calls = 0
        self.credential_ref: str | None = None

    def bind_mock_credential(self, credential_ref: str) -> None:
        self.credential_ref = credential_ref

    def active_for(self, grant_ref: str, user_ref: str, account_ref: str,
                   calendar_ref: str) -> bool:
        return (self.active and grant_ref == self.grant_id and user_ref == self.user_ref
                and account_ref == self.account_ref and calendar_ref == self.calendar_ref)

    def check(self, invocation: RuntimeToolInvocationV1,
              binding: AdapterDescriptor) -> GrantDecision:
        self.calls += 1
        call = invocation.tool_call
        try:
            start, end, _ = calendar_window(call.arguments)
        except ValueError:
            return GrantDecision(allowed=False)
        allowed = (
            self.credential_ref is not None and binding.binding_id == "calendar-read-mock-v1"
            and call.authorization_context == {"user_ref": self.user_ref, "grant_id": self.grant_id}
            and call.scope["resources"] == [self.account_ref, self.calendar_ref]
            and call.arguments["account_ref"] == self.account_ref
            and call.arguments["calendar_ref"] == self.calendar_ref
            and self.window_start <= start and end <= self.window_end
            and self.active_for(self.grant_id, self.user_ref, self.account_ref, self.calendar_ref)
        )
        return GrantDecision(allowed=allowed, binding_id=binding.binding_id if allowed else None,
                             credential_ref=self.credential_ref if allowed else None)
