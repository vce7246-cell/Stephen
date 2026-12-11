"""Broker-controlled, read-only Google Calendar authentication and HTTP boundary."""

import json
import urllib.error
import urllib.parse
import urllib.request

from runtime.credentials.contracts import CredentialRejected, CredentialUseV1, ScopedLeaseV1
from runtime.credentials.google_oauth import CALENDAR_SCOPE, GoogleOAuthBroker


CALENDAR_FIELDS = ("nextPageToken,accessRole,timeZone,"
                   "items(id,etag,status,summary,start,end,transparency,visibility,"
                   "recurringEventId,originalStartTime)")
_PARAMS = frozenset({"timeMin", "timeMax", "timeZone", "maxResults",
                     "singleEvents", "orderBy", "showDeleted", "fields"})
_BINDING = "google-calendar-events-list/v3"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None  # Never send Authorization to a redirected host.


def _read_google(url: str, access_token: str) -> tuple[int, dict]:
    request = urllib.request.Request(
        url, headers={"Authorization": "Bearer " + access_token,
                      "Accept": "application/json"}, method="GET")
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=10) as response:
            status, raw = response.status, response.read(1024 * 1024 + 1)
    except urllib.error.HTTPError as error:
        if error.code in {301, 302, 303, 307, 308}:
            raise OSError("unexpected Google redirect") from None
        status, raw = error.code, error.read(1024 * 1024 + 1)
    except urllib.error.URLError:
        raise OSError("Google Calendar unavailable") from None
    if len(raw) > 1024 * 1024:
        raise OSError("oversized Calendar response")
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError):
        raise OSError("invalid Calendar response") from None
    if not isinstance(body, dict):
        raise OSError("invalid Calendar response")
    return status, body


class BrokerAuthorizedCalendarRead:
    """Only this Broker-side service unwraps an access token, never the provider."""

    def __init__(self, broker: GoogleOAuthBroker, secret_store,
                 calendar_bindings: dict[tuple[str, str], str]) -> None:
        if not isinstance(broker, GoogleOAuthBroker):
            raise TypeError("real Google credential broker required")
        self.__broker, self.__secrets = broker, secret_store
        self.__calendar_bindings = dict(calendar_bindings)

    def calendar_events_list(self, lease: ScopedLeaseV1, calendar_id: str,
                             params: dict) -> tuple[int, dict]:
        if (not isinstance(lease, ScopedLeaseV1) or lease.provider != "google"
                or lease.allowed_binding_ref != _BINDING
                or lease.client_binding_ref != self.__broker.client_binding_ref
                or lease.required_scopes != (CALENDAR_SCOPE,)
                or not isinstance(calendar_id, str) or not calendar_id
                or self.__calendar_bindings.get((lease.account_ref, lease.resource_ref))
                   != calendar_id
                or not isinstance(params, dict)
                or not _PARAMS <= params.keys()
                or set(params) - _PARAMS - {"pageToken"}
                or params["fields"] != CALENDAR_FIELDS
                or type(params["maxResults"]) is not int
                or not 1 <= params["maxResults"] <= 100
                or params["singleEvents"] is not True
                or params["orderBy"] != "startTime"
                or params["showDeleted"] is not False
                or any(not isinstance(params[key], str) or not params[key]
                       for key in ("timeMin", "timeMax", "timeZone"))
                or "pageToken" in params and
                   (not isinstance(params["pageToken"], str) or not params["pageToken"]
                    or len(params["pageToken"]) > 2048)):
            raise CredentialRejected("binding_mismatch")
        use = CredentialUseV1(
            credential_ref=lease.credential_ref, local_user_ref=lease.local_user_ref,
            account_ref=lease.account_ref, provider="google",
            client_binding_ref=lease.client_binding_ref, provider_binding_ref=_BINDING,
            required_scopes=(CALENDAR_SCOPE,), resource_ref=lease.resource_ref,
            tool_call_id=lease.tool_call_id, grant_ref=lease.grant_ref,
            deadline_at=lease.expires_at)
        self._check(lease, use, False)
        try:
            token = self.__secrets.access_token(lease.credential_ref, lease.binding_revision)
        except Exception:
            raise CredentialRejected("credential_unavailable") from None
        url = ("https://www.googleapis.com/calendar/v3/calendars/" +
               urllib.parse.quote(calendar_id, safe="") + "/events?" +
               urllib.parse.urlencode({key: str(value).lower() if type(value) is bool else value
                                       for key, value in params.items()}))
        try:
            return _read_google(url, token)
        finally:
            self._check(lease, use, True)

    def _check(self, lease: ScopedLeaseV1, use: CredentialUseV1, observed: bool) -> None:
        validation = self.__broker.validate_lease(lease, use)
        if not validation.valid:
            raise CredentialRejected(validation.reason_code or "credential_unavailable",
                                     read_occurred=observed)


class BrokerAuthorizedCalendarWrite:
    """Broker-side allowlist for two owned-calendar event writes."""

    def __init__(self, broker: GoogleOAuthBroker, secret_store,
                 calendar_bindings: dict[tuple[str, str], str], *,
                 disable_default_reminders: bool = False) -> None:
        if not isinstance(broker, GoogleOAuthBroker):
            raise TypeError("real Google credential broker required")
        self._broker, self._secrets = broker, secret_store
        self._bindings = dict(calendar_bindings)
        self._disable_default_reminders = disable_default_reminders

    def calendar_event_write(self, lease: ScopedLeaseV1, calendar_id: str,
                             operation: str, event_id: str | None,
                             body: dict, etag: str | None) -> tuple[int, dict]:
        from runtime.credentials.google_oauth import CALENDAR_WRITE_BINDING, CALENDAR_WRITE_SCOPE
        if (not isinstance(lease, ScopedLeaseV1) or lease.provider != "google"
                or lease.allowed_binding_ref != CALENDAR_WRITE_BINDING
                or lease.client_binding_ref != self._broker.client_binding_ref
                or lease.required_scopes != (CALENDAR_WRITE_SCOPE,)
                or self._bindings.get((lease.account_ref, lease.resource_ref)) != calendar_id
                or operation not in {"insert", "patch"}
                or type(body) is not dict):
            raise CredentialRejected("binding_mismatch")
        if operation == "insert":
            valid = (event_id is None and etag is None
                     and set(body) == {"id", "summary", "start", "end"})
        else:
            valid = (isinstance(event_id, str) and 5 <= len(event_id) <= 1024
                     and isinstance(etag, str) and 1 <= len(etag) <= 256
                     and set(body) == {"start", "end"})
        if not valid or not all(set(body[key]) == {"dateTime", "timeZone"}
                                for key in ("start", "end")):
            raise CredentialRejected("binding_mismatch")
        use = CredentialUseV1(
            credential_ref=lease.credential_ref, local_user_ref=lease.local_user_ref,
            account_ref=lease.account_ref, provider="google",
            client_binding_ref=lease.client_binding_ref,
            provider_binding_ref=CALENDAR_WRITE_BINDING,
            required_scopes=(CALENDAR_WRITE_SCOPE,), resource_ref=lease.resource_ref,
            tool_call_id=lease.tool_call_id, grant_ref=lease.grant_ref,
            deadline_at=lease.expires_at)
        if not self._broker.validate_lease(lease, use).valid:
            raise CredentialRejected("credential_unavailable")
        try:
            token = self._secrets.access_token(lease.credential_ref, lease.binding_revision)
        except Exception:
            raise CredentialRejected("credential_unavailable") from None
        root = ("https://www.googleapis.com/calendar/v3/calendars/" +
                urllib.parse.quote(calendar_id, safe="") + "/events")
        if operation == "patch":
            root += "/" + urllib.parse.quote(event_id, safe="")
        url = root + "?sendUpdates=none&fields=id,etag,status,summary,start,end"
        if operation == "insert" and self._disable_default_reminders:
            body = {**body, "reminders": {"useDefault": False, "overrides": []}}
        request = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + token,
                     "Accept": "application/json", "Content-Type": "application/json",
                     **({"If-Match": etag} if etag else {})},
            method="POST" if operation == "insert" else "PATCH")
        try:
            with urllib.request.build_opener(_NoRedirect()).open(request, timeout=10) as response:
                status, raw = response.status, response.read(1024 * 1024 + 1)
        except urllib.error.HTTPError as error:
            if error.code in {301, 302, 303, 307, 308}:
                raise OSError("unexpected Google redirect") from None
            status, raw = error.code, error.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise OSError("oversized Calendar response")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError):
            raise OSError("invalid Calendar response") from None
        if not isinstance(payload, dict):
            raise OSError("invalid Calendar response")
        if not self._broker.validate_lease(lease, use).valid:
            raise OSError("write result cannot be verified")
        return status, payload
