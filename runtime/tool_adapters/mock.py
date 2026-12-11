"""In-memory fake calendar; no credentials, network, or real calendar access."""

from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.tool_adapters.base import (
    AdapterDescriptor, GrantDecision, ProviderRequest, ProviderResponse,
)
from runtime.tool_adapters.registry import ToolAdapterRegistry


FAKE_CALENDAR = AdapterDescriptor(
    tool_id="fake_calendar.read", capability="fake-calendar-read",
    tool_versions=("1.0",), binding_id="fake-calendar-v1", provider_version="1.0",
    effects=("read-external",), read_only=True,
)


class FakeCalendarSemanticAdapter:
    def prepare(self, call: ToolCallV1, authorization: GrantDecision,
                binding: AdapterDescriptor, idempotency_key: str) -> ProviderRequest:
        if set(call.arguments) != {"calendar_ref", "start", "end"}:
            raise ValueError("fake calendar requires calendar_ref, start and end")
        calendar_ref = call.arguments["calendar_ref"]
        if (not isinstance(calendar_ref, str) or calendar_ref not in call.scope["resources"]
                or not all(isinstance(call.arguments[key], str) and call.arguments[key]
                           for key in ("start", "end"))):
            raise ValueError("calendar is outside the call scope")
        return ProviderRequest(
            binding_id=binding.binding_id, call_id=call.call_id,
            idempotency_key=idempotency_key, resources=(calendar_ref,),
            arguments={"calendar_id": calendar_ref, "time_min": call.arguments["start"],
                       "time_max": call.arguments["end"]},
            credential_ref=authorization.credential_ref,
        )

    def normalize(self, call: ToolCallV1, response: ProviderResponse) -> ToolResultV1:
        if response.status not in {"success", "partial", "error"}:
            raise ValueError("unsupported provider status")
        if response.status == "success":
            if not isinstance(response.payload, dict) or not isinstance(response.payload.get("items"), list):
                raise ValueError("invalid fake calendar payload")
            events = []
            for item in response.payload["items"]:
                if not isinstance(item, dict) or set(item) != {"id", "title"}:
                    raise ValueError("invalid fake calendar event")
                events.append({"event_ref": item["id"], "title": item["title"]})
            data = {"events": events}
        else:
            data = None
        return ToolResultV1(
            contract_version=VERSION, call_id=call.call_id, tool_id=call.tool_id,
            status=response.status, data=data,
            observed_effects=list(response.observed_effects),
            changed_resources=list(response.changed_resources),
            provenance=list(response.provenance), audit={"provider": "fake-calendar"},
            error={"code": response.error_code or "fake_provider_error"}
            if response.status == "error" else None,
        )


class FakeCalendarProvider:
    def __init__(self) -> None:
        self.calls: list[ProviderRequest] = []

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        if request.binding_id != FAKE_CALENDAR.binding_id or request.credential_ref is not None:
            raise ValueError("fake calendar accepts no credentials")
        self.calls.append(request)
        return ProviderResponse(
            status="success", payload={"items": [{"id": "fake-event-1", "title": "Example"}]},
            observed_effects=("read-external",), changed_resources=(),
            provenance=("fake-calendar:fake-event-1",), effect_certainty="no_effect",
            provider_ref="fake-calendar:fixture-v1",
        )


def fake_calendar_registry(provider: FakeCalendarProvider | None = None) -> ToolAdapterRegistry:
    registry = ToolAdapterRegistry()
    registry.register(FAKE_CALENDAR, FakeCalendarSemanticAdapter(), provider or FakeCalendarProvider())
    return registry
