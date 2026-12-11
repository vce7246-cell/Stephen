"""Calendar read semantics and a deterministic, in-memory provider."""

import json
from datetime import date, datetime, time, timedelta, timezone
from importlib.metadata import files
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.tool_adapters.base import (
    AdapterDescriptor, GrantDecision, ProviderRequest, ProviderResponse,
)
from runtime.tool_adapters.registry import ToolAdapterRegistry


CANDIDATE_REGISTRY = Path(__file__).resolve().parents[2] / "tools" / "registry-v1.1-candidate.json"


def _registry_path() -> Path:
    if CANDIDATE_REGISTRY.is_file():
        return CANDIDATE_REGISTRY
    resource = Path("share", "stephen", CANDIDATE_REGISTRY.name)
    # pip --target installs data next to packages. Venv and user installs record
    # the location relative to site-packages in the distribution's RECORD.
    target = CANDIDATE_REGISTRY.parents[1] / resource
    if target.is_file():
        return target
    for entry in files("stephen-tui") or ():
        if entry.parts[-3:] == resource.parts:
            return Path(entry.locate())
    raise FileNotFoundError(resource)


def _boundary(value: dict, zone: ZoneInfo) -> dict:
    if "date" in value:
        if set(value) != {"date"}:
            raise ValueError("invalid all-day boundary")
        date.fromisoformat(value["date"])
        return {"date": value["date"]}
    if set(value) not in ({"dateTime"}, {"dateTime", "timeZone"}):
        raise ValueError("invalid timed boundary")
    stamp = datetime.fromisoformat(value["dateTime"])
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("event timestamp requires an offset")
    return {"dateTime": stamp.astimezone(zone).isoformat(), "timeZone": zone.key}


def calendar_window(arguments: dict) -> tuple[datetime, datetime, ZoneInfo]:
    if set(arguments) != {"account_ref", "calendar_ref", "window_start", "window_end",
                          "display_timezone"}:
        raise ValueError("calendar.read requires the exact input schema")
    if any(not isinstance(arguments[key], str) or not arguments[key].strip()
           for key in arguments):
        raise ValueError("calendar references, timestamps and timezone are required")
    try:
        start = datetime.fromisoformat(arguments["window_start"])
        end = datetime.fromisoformat(arguments["window_end"])
        display_zone = ZoneInfo(arguments["display_timezone"])
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("invalid calendar window or timezone") from exc
    if (start.tzinfo is None or end.tzinfo is None or start.utcoffset() is None
            or end.utcoffset() is None or not start < end
            or end - start > timedelta(days=31)):
        raise ValueError("calendar window must be offset-aware and at most 31 days")
    return start, end, display_zone


class CalendarReadSemanticAdapter:
    def prepare(self, call: ToolCallV1, authorization: GrantDecision,
                binding: AdapterDescriptor, idempotency_key: str) -> ProviderRequest:
        calendar_window(call.arguments)
        account_ref = call.arguments["account_ref"]
        calendar_ref = call.arguments["calendar_ref"]
        if set(call.scope["resources"]) != {account_ref, calendar_ref}:
            raise ValueError("account and calendar must match the call scope")
        return ProviderRequest(
            binding_id=binding.binding_id, call_id=call.call_id,
            idempotency_key=idempotency_key, resources=(account_ref, calendar_ref),
            arguments={"operation": "fake_calendar.read", "account_ref": account_ref,
                       "calendar_id": calendar_ref,
                       "time_min": call.arguments["window_start"],
                       "time_max": call.arguments["window_end"],
                       "display_timezone": call.arguments["display_timezone"]},
            credential_ref=authorization.credential_ref,
        )

    def normalize(self, call: ToolCallV1, response: ProviderResponse) -> ToolResultV1:
        if response.status not in {"success", "partial"} or not isinstance(response.payload, dict):
            raise ValueError("invalid mock calendar response")
        payload = response.payload
        if not isinstance(payload.get("items"), list) or type(payload.get("complete")) is not bool:
            raise ValueError("invalid mock calendar payload")
        if (response.status == "success") != payload["complete"]:
            raise ValueError("status and completeness differ")
        _, _, zone = calendar_window(call.arguments)
        events = []
        for item in payload["items"]:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not isinstance(item.get("start"), dict) or not isinstance(item.get("end"), dict)):
                raise ValueError("invalid mock calendar event")
            private = item.get("visibility") == "private"
            event = {
                "event_ref": f"mock-calendar:{call.arguments['calendar_ref']}:{item['id']}",
                "status": item.get("status", "confirmed"),
                "start": _boundary(item["start"], zone),
                "end": _boundary(item["end"], zone),
                "all_day": "date" in item["start"],
                "busy": item.get("transparency") != "transparent",
                "data_classification": "sensitive" if private else call.data_classification,
            }
            if not private and isinstance(item.get("summary"), str):
                event["title"] = item["summary"]
            events.append(event)
        data = {
            "account_ref": call.arguments["account_ref"],
            "calendar_ref": call.arguments["calendar_ref"],
            "window_start": call.arguments["window_start"],
            "window_end": call.arguments["window_end"],
            "display_timezone": call.arguments["display_timezone"],
            "events": events, "complete": payload["complete"],
            "observed_at": payload["observed_at"],
        }
        if not payload["complete"]:
            data["incomplete_reason"] = payload["incomplete_reason"]
        return ToolResultV1(
            contract_version=VERSION, call_id=call.call_id, tool_id=call.tool_id,
            status=response.status, data=data,
            observed_effects=list(response.observed_effects),
            changed_resources=list(response.changed_resources),
            provenance=list(response.provenance),
            audit={"provider": "mock-calendar", "complete": payload["complete"]},
        )


def _event_interval(item: dict, zone: ZoneInfo) -> tuple[datetime, datetime]:
    start = item["start"]
    end = item["end"]
    if "date" in start and "date" in end:
        return (datetime.combine(date.fromisoformat(start["date"]), time.min, zone),
                datetime.combine(date.fromisoformat(end["date"]), time.min, zone))
    if "dateTime" in start and "dateTime" in end:
        first = datetime.fromisoformat(start["dateTime"])
        last = datetime.fromisoformat(end["dateTime"])
        if first.tzinfo is not None and last.tzinfo is not None:
            return first, last
    raise ValueError("invalid mock event interval")


class MockCalendarReadProvider:
    def __init__(self, events: list[dict] | None = None, *, complete: bool = True) -> None:
        self.events = events if events is not None else []
        self.complete = complete
        self.calls: list[ProviderRequest] = []

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        if (request.binding_id != "calendar-read-mock-v1" or request.credential_ref is not None
                or request.arguments.get("operation") != "fake_calendar.read"):
            raise ValueError("mock calendar accepts no credentials")
        self.calls.append(request)
        start, end, zone = calendar_window({
            "account_ref": request.arguments["account_ref"],
            "calendar_ref": request.arguments["calendar_id"],
            "window_start": request.arguments["time_min"],
            "window_end": request.arguments["time_max"],
            "display_timezone": request.arguments["display_timezone"],
        })
        selected = []
        for item in self.events:
            event_start, event_end = _event_interval(item, zone)
            if event_start < end and event_end > start:
                selected.append(item)
        selected.sort(key=lambda item: _event_interval(item, zone)[0])
        over_limit = len(selected) > 500
        complete = self.complete and not over_limit
        selected = selected[:500]
        payload = {"items": selected, "complete": complete,
                   "observed_at": datetime.now(timezone.utc).isoformat()}
        if not complete:
            payload["incomplete_reason"] = "event_limit" if over_limit else "page_limit"
        return ProviderResponse(
            status="success" if complete else "partial", payload=payload,
            observed_effects=("read-external",), changed_resources=(),
            provenance=tuple(f"mock-calendar:{request.arguments['calendar_id']}:{item['id']}"
                             for item in selected), effect_certainty="no_effect",
            provider_ref="mock-calendar:read-v1",
        )


def calendar_read_mock_registry(provider: MockCalendarReadProvider,
                                broker, *, user_ref: str, grant_ref: str) -> ToolAdapterRegistry:
    candidate = json.loads(_registry_path().read_text(encoding="utf-8"))
    if (candidate.get("schema_version") != "1.1-candidate"
            or candidate.get("status") != "mock-only" or len(candidate.get("tools", [])) != 1):
        raise ValueError("calendar candidate is not a single mock-only tool")
    tool = candidate["tools"][0]
    binding = tool["provider"]
    if (tool["id"] != "calendar.read" or tool["capabilities"] != ["calendar-read"]
            or tool["effects"] != ["read-external"] or binding["type"] != "mock"
            or binding["binding"]["adapter_id"] != "calendar-read-mock-v1"
            or binding["binding"]["operation"] != "fake_calendar.read"):
        raise ValueError("unexpected calendar candidate binding")
    descriptor = AdapterDescriptor(
        tool_id=tool["id"], capability=tool["capabilities"][0],
        tool_versions=(tool["version"],), binding_id=binding["binding"]["adapter_id"],
        provider_version=binding["binding"]["version"],
        effects=tuple(tool["effects"]), read_only=True,
    )
    registry = ToolAdapterRegistry()
    from runtime.tool_adapters.calendar_brokered import BrokeredCalendarMockProvider

    registry.register(descriptor, CalendarReadSemanticAdapter(), BrokeredCalendarMockProvider(
        broker, provider, user_ref=user_ref, grant_ref=grant_ref,
    ))
    return registry
