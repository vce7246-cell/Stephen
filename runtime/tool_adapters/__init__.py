"""Opt-in external tool adapter framework; not wired into Runtime Core."""

from runtime.tool_adapters.base import (
    AdapterDescriptor, GrantChecker, GrantDecision, ProviderAdapter, ProviderRequest,
    ProviderResponse, RuntimeToolInvocationV1, RuntimeToolOutcomeV1, ToolSemanticAdapter,
)
from runtime.tool_adapters.mock import (
    FAKE_CALENDAR, FakeCalendarProvider, FakeCalendarSemanticAdapter, fake_calendar_registry,
)
from runtime.tool_adapters.calendar_mock import (
    CalendarReadSemanticAdapter, MockCalendarReadProvider, calendar_read_mock_registry,
)
from runtime.tool_adapters.registry import AdapterRegistryError, ToolAdapterRegistry
from runtime.tool_adapters.service import ExternalToolExecutor

__all__ = [
    "AdapterDescriptor", "GrantChecker", "GrantDecision", "ProviderAdapter", "ProviderRequest",
    "ProviderResponse", "RuntimeToolInvocationV1", "RuntimeToolOutcomeV1", "ToolSemanticAdapter",
    "AdapterRegistryError", "ToolAdapterRegistry", "ExternalToolExecutor", "FAKE_CALENDAR",
    "FakeCalendarProvider", "FakeCalendarSemanticAdapter", "fake_calendar_registry",
    "CalendarReadSemanticAdapter", "MockCalendarReadProvider", "calendar_read_mock_registry",
]
