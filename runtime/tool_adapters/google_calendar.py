"""Google Calendar Events.list read provider; auth remains inside the Broker."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.credentials import CredentialRejected, CredentialUseV1, ScopedLeaseV1
from runtime.credentials.calendar_transport import CALENDAR_FIELDS
from runtime.credentials.google_oauth import CALENDAR_WRITE_BINDING, CALENDAR_WRITE_SCOPE
from runtime.tool_adapters.base import (
    GrantDecision, AdapterDescriptor, ProviderRequest, ProviderResponse,
)
from runtime.tool_adapters.calendar_brokered import CALENDAR_READ_SCOPE
from runtime.tool_adapters.calendar_mock import _boundary, calendar_window


GOOGLE_BINDING = "google-calendar-events-list/v3"
FIELDS = CALENDAR_FIELDS
EVENT_FIELDS = frozenset({"id", "etag", "status", "summary", "start", "end", "transparency",
                          "visibility", "recurringEventId", "originalStartTime"})
QUOTA_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"})


@dataclass(frozen=True)
class EventsListRequest:
    calendar_id: str
    params: dict[str, Any]
    # Model only: no URL, auth header, token or network client.


@dataclass(frozen=True)
class EventsListReply:
    status_code: int
    body: dict[str, Any]


class EventsListTransport(Protocol):
    def list_events(self, request: EventsListRequest, lease: ScopedLeaseV1) -> EventsListReply: ...


class GoogleCalendarHTTPTransport:
    """Passes a lease and whitelisted request to Broker-controlled authenticated IO."""

    def __init__(self, broker) -> None:
        self.broker = broker

    def list_events(self, request: EventsListRequest, lease: ScopedLeaseV1) -> EventsListReply:
        status, body = self.broker.calendar_events_list(lease, request.calendar_id, request.params)
        return EventsListReply(status, body)


class CalendarLeaseBroker(Protocol):
    def now(self) -> datetime: ...
    def acquire(self, use: CredentialUseV1) -> ScopedLeaseV1: ...
    def validate_lease(self, lease: ScopedLeaseV1, use: CredentialUseV1): ...


class GoogleCalendarReadSemanticAdapter:
    def prepare(self, call: ToolCallV1, authorization: GrantDecision,
                binding: AdapterDescriptor, idempotency_key: str) -> ProviderRequest:
        calendar_window(call.arguments)
        account, calendar = call.arguments["account_ref"], call.arguments["calendar_ref"]
        if (binding.binding_id != GOOGLE_BINDING or not authorization.credential_ref
                or set(call.scope["resources"]) != {account, calendar}):
            raise ValueError("unapproved Google calendar binding")
        return ProviderRequest(
            binding_id=binding.binding_id, call_id=call.call_id,
            idempotency_key=idempotency_key, resources=(account, calendar),
            arguments={"operation": "google_calendar.events.list", **call.arguments},
            credential_ref=authorization.credential_ref,
        )

    def normalize(self, call: ToolCallV1, response: ProviderResponse) -> ToolResultV1:
        if response.status in {"error", "denied"}:
            return ToolResultV1(
                contract_version=VERSION, call_id=call.call_id, tool_id=call.tool_id,
                status=response.status, data=None, observed_effects=list(response.observed_effects),
                changed_resources=[], provenance=[], audit={"provider": "google-calendar"},
                error={"code": response.error_code or "provider_unverified"},
            )
        payload = response.payload
        if (response.status not in {"success", "partial"} or not isinstance(payload, dict)
                or not isinstance(payload.get("items"), list)
                or type(payload.get("complete")) is not bool
                or (response.status == "success") != payload["complete"]):
            raise ValueError("invalid Google calendar response")
        _, _, zone = calendar_window(call.arguments)
        events = [_normalize_event(item, call, zone) for item in payload["items"]]
        data = {**call.arguments, "events": events, "complete": payload["complete"],
                "observed_at": payload["observed_at"]}
        if not payload["complete"]:
            data["incomplete_reason"] = payload["incomplete_reason"]
        return ToolResultV1(
            contract_version=VERSION, call_id=call.call_id, tool_id=call.tool_id,
            status=response.status, data=data,
            observed_effects=list(response.observed_effects), changed_resources=[],
            provenance=list(response.provenance),
            audit={"provider": "google-calendar", "complete": payload["complete"]},
        )


def _normalize_event(item: dict, call: ToolCallV1, zone: ZoneInfo) -> dict:
    if (not isinstance(item.get("id"), str) or not item["id"]
            or not isinstance(item.get("start"), dict)
            or not isinstance(item.get("end"), dict)):
        raise ValueError("invalid event")
    private = item.get("visibility") in {"private", "confidential"}
    event = {
        "event_ref": f"google-calendar:{call.arguments['account_ref']}:{call.arguments['calendar_ref']}:{item['id']}",
        "event_id": item["id"], "etag": item.get("etag"),
        "status": item.get("status", "confirmed"),
        "start": _boundary(item["start"], zone), "end": _boundary(item["end"], zone),
        "all_day": "date" in item["start"],
        "busy": item.get("status") != "cancelled" and item.get("transparency") != "transparent",
        "data_classification": "sensitive" if private else call.data_classification,
    }
    if not private and isinstance(item.get("summary"), str):
        event["title"] = item["summary"]
    if isinstance(item.get("recurringEventId"), str):
        event["recurring_instance_ref"] = (
            f"google-calendar:{call.arguments['calendar_ref']}:{item['recurringEventId']}")
    return event


def build_events_list_request(calendar_id: str, arguments: dict,
                              page_token: str | None = None,
                              max_results: int = 100) -> EventsListRequest:
    if not isinstance(calendar_id, str) or not calendar_id.strip():
        raise ValueError("bound calendar ID required")
    if type(max_results) is not int or not 1 <= max_results <= 100:
        raise ValueError("maxResults must be 1..100")
    start, end, zone = calendar_window(arguments)
    params: dict[str, Any] = {
        "timeMin": start.isoformat(), "timeMax": end.isoformat(),
        "timeZone": zone.key, "maxResults": max_results, "singleEvents": True,
        "orderBy": "startTime", "showDeleted": False, "fields": FIELDS,
    }
    if page_token is not None:
        if not isinstance(page_token, str) or not page_token:
            raise ValueError("invalid page token")
        params["pageToken"] = page_token
    return EventsListRequest(calendar_id, params)


def _error_code(reply: EventsListReply) -> tuple[str, str]:
    error = reply.body.get("error") if isinstance(reply.body, dict) else None
    details = error.get("errors") if isinstance(error, dict) else None
    reason = details[0].get("reason") if isinstance(details, list) and details and isinstance(details[0], dict) else None
    if reply.status_code == 401:
        return "denied", "reauth_required"
    if reply.status_code == 429 or reply.status_code == 403 and reason in QUOTA_REASONS:
        return "error", "provider_quota"
    if reply.status_code == 403 and reason == "insufficientPermissions":
        return "denied", "insufficient_scope"
    if reply.status_code in {403, 404}:
        return "denied", "calendar_access_denied"
    return "error", "provider_unavailable" if reply.status_code >= 500 else "provider_unverified"


class GoogleCalendarProvider:
    """Opt-in read provider; transport never receives tokens or Secret Store access."""

    def __init__(self, broker: CalendarLeaseBroker, transport: EventsListTransport,
                 calendar_bindings: dict[tuple[str, str], str], *,
                 user_ref: str, grant_ref: str, client_binding_ref: str,
                 max_results: int = 100) -> None:
        if type(max_results) is not int or not 1 <= max_results <= 100:
            raise ValueError("maxResults must be 1..100")
        self.broker, self.transport = broker, transport
        self.calendar_bindings = dict(calendar_bindings)
        self.user_ref, self.grant_ref = user_ref, grant_ref
        self.client_binding_ref = client_binding_ref
        self.max_results = max_results

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        args = request.arguments
        if (request.binding_id != GOOGLE_BINDING or not request.credential_ref
                or not isinstance(args, dict)
                or set(args) != {"operation", "account_ref", "calendar_ref", "window_start",
                                 "window_end", "display_timezone"}
                or args["operation"] != "google_calendar.events.list"
                or request.resources != (args["account_ref"], args["calendar_ref"])):
            raise CredentialRejected("binding_mismatch")
        calendar_id = self.calendar_bindings.get(request.resources)
        if not calendar_id:
            raise CredentialRejected("binding_mismatch")
        logical = {key: value for key, value in args.items() if key != "operation"}
        build_events_list_request(calendar_id, logical, max_results=self.max_results)
        use = CredentialUseV1(
            credential_ref=request.credential_ref, local_user_ref=self.user_ref,
            account_ref=request.resources[0], provider="google",
            client_binding_ref=self.client_binding_ref, provider_binding_ref=GOOGLE_BINDING,
            required_scopes=(CALENDAR_READ_SCOPE,), resource_ref=request.resources[1],
            tool_call_id=request.call_id, grant_ref=self.grant_ref,
            deadline_at=self.broker.now() + timedelta(minutes=5),
        )
        lease = self.broker.acquire(use)
        items: list[dict] = []
        page_token = None
        observed = False
        seen_tokens: set[str] = set()
        for page in range(5):
            self._check(lease, use, observed)
            model = build_events_list_request(calendar_id, logical, page_token,
                                              self.max_results)
            try:
                reply = self.transport.list_events(model, lease)
            except CredentialRejected:
                raise
            except Exception:
                return self._failure("provider_unavailable", "error", items, observed)
            observed = True
            self._check(lease, use, observed)
            if not isinstance(reply, EventsListReply) or not isinstance(reply.body, dict):
                return self._failure("provider_unverified", "error", items, observed)
            if reply.status_code != 200:
                status, code = _error_code(reply)
                return self._failure(code, status, items, observed)
            body = reply.body
            if body.get("accessRole") != "owner" or not isinstance(body.get("items"), list):
                return self._failure("provider_unverified", "error", items, observed)
            page_items = body["items"]
            if len(page_items) > self.max_results or any(
                   not isinstance(item, dict) or not EVENT_FIELDS.issuperset(item.keys())
                   or not isinstance(item.get("id"), str) or not item["id"]
                   or not isinstance(item.get("start"), dict)
                   or not isinstance(item.get("end"), dict) for item in page_items):
                return self._failure("provider_unverified", "error", items, observed)
            try:
                zone = ZoneInfo(logical["display_timezone"])
                for item in page_items:
                    _boundary(item["start"], zone)
                    _boundary(item["end"], zone)
                    if ("date" in item["start"]) != ("date" in item["end"]):
                        raise ValueError("mixed event boundaries")
            except (ValueError, TypeError, KeyError):
                return self._failure("provider_unverified", "error", items, observed)
            if len(items) + len(page_items) > 500:
                items.extend(page_items[:500 - len(items)])
                return self._partial(items, "event_limit")
            items.extend(page_items)
            page_token = body.get("nextPageToken")
            if page_token is None:
                return self._result("success", items, True)
            if not isinstance(page_token, str) or not page_token or page_token in seen_tokens:
                return self._failure("provider_unverified", "error", items, observed)
            seen_tokens.add(page_token)
        return self._partial(items, "page_limit")

    def _check(self, lease: ScopedLeaseV1, use: CredentialUseV1, observed: bool) -> None:
        validation = self.broker.validate_lease(lease, use)
        if not validation.valid:
            raise CredentialRejected(validation.reason_code or "credential_unavailable",
                                     read_occurred=observed)

    def _result(self, status: str, items: list[dict], complete: bool,
                reason: str | None = None) -> ProviderResponse:
        payload = {"items": items, "complete": complete,
                   "observed_at": self.broker.now().astimezone(timezone.utc).isoformat()}
        if reason:
            payload["incomplete_reason"] = reason
        return ProviderResponse(
            status=status, payload=payload, observed_effects=("read-external",),
            changed_resources=(), provenance=(), effect_certainty="no_effect",
            provider_ref="google-calendar:events.list/v3",
        )

    def _partial(self, items: list[dict], reason: str) -> ProviderResponse:
        return self._result("partial", items, False, reason)

    def _failure(self, code: str, status: str, items: list[dict], observed: bool) -> ProviderResponse:
        if items and status == "error":
            return self._partial(items, code)
        return ProviderResponse(
            status=status, payload=None,
            observed_effects=("read-external",) if observed else (),
            changed_resources=(), provenance=(), effect_certainty="no_effect",
            error_code=code,
        )


class GoogleCalendarWriteProvider(GoogleCalendarProvider):
    """The existing Google provider's owned-event write path."""

    def __init__(self, broker, transport, calendar_bindings, *, user_ref: str,
                 grant_ref: str, client_binding_ref: str):
        super().__init__(broker, transport, calendar_bindings, user_ref=user_ref,
                         grant_ref=grant_ref, client_binding_ref=client_binding_ref)

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        args = request.arguments
        if (request.binding_id != CALENDAR_WRITE_BINDING or not request.credential_ref
                or type(args) is not dict
                or request.resources != (args.get("account_ref"), args.get("calendar_ref"))
                or args.get("operation") not in {"insert", "patch"}):
            raise CredentialRejected("binding_mismatch")
        calendar_id = self.calendar_bindings.get(request.resources)
        if not calendar_id:
            raise CredentialRejected("binding_mismatch")
        use = CredentialUseV1(
            request.credential_ref, self.user_ref, request.resources[0], "google",
            self.client_binding_ref, CALENDAR_WRITE_BINDING, (CALENDAR_WRITE_SCOPE,),
            request.resources[1], request.call_id, self.grant_ref,
            self.broker.now() + timedelta(minutes=5))
        lease = self.broker.acquire(use)
        body = {"start": {"dateTime": args["start_time"], "timeZone": args["timezone"]},
                "end": {"dateTime": args["end_time"], "timeZone": args["timezone"]}}
        if args["operation"] == "insert":
            event_id = "pa" + request.idempotency_key.replace("-", "")
            body.update({"id": event_id, "summary": args["title"]})
            target_id, etag = None, None
        else:
            target_id, etag = args["event_id"], args["etag"]
        status, payload = self.transport.calendar_event_write(
            lease, calendar_id, args["operation"], target_id, body, etag)
        if status in {200, 201}:
            if (payload.get("id") != (target_id or event_id)
                    or payload.get("status") != "confirmed"):
                raise ValueError("unverified Google write response")
            return ProviderResponse(
                "success", {"event_id": payload["id"], "status": "confirmed"},
                ("write-external",), (f"google-calendar:{calendar_id}:{payload['id']}",),
                (), "observed", provider_ref="google-calendar:events.write/v3")
        if status == 409:
            return ProviderResponse("error", None, (), (), (), "unknown",
                                    error_code="event_exists_or_prior_write")
        if status in {400, 401, 403, 404, 412}:
            code = "stale_event" if status == 412 else "calendar_write_denied"
            return ProviderResponse("denied", None, (), (), (), "no_effect",
                                    error_code=code)
        return ProviderResponse("error", None, (), (), (), "unknown",
                                error_code="write_result_unknown")
