"""Broker-controlled Gmail GETs for mail lists and filenames; no body fields."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from runtime.credentials.contracts import CredentialRejected, CredentialUseV1, ScopedLeaseV1
from runtime.credentials.google_oauth import GoogleOAuthBroker
from runtime.tool_adapters.google_gmail import (
    GET_ATTACHMENT_FIELDS, GET_ATTACHMENT_STRUCTURE_FIELDS,
    GET_BODY_STRUCTURE_FIELDS, GET_BODY_TEXT_FIELDS,
    GET_FIELDS, GMAIL_BINDING, GMAIL_READ_SCOPE, HEADERS, LIST_FIELDS,
    GmailGetRequest, GmailListRequest, GmailReply, GmailTransportError,
)


_BASE = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
_MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_ATTACHMENT_ID = re.compile(r"[A-Za-z0-9._~-]{1,2048}\Z")
_WINDOW = re.compile(r"after:[0-9]{1,12} before:[0-9]{1,12}(?: is:unread)?\Z")


def _attachment_part(part, depth=0):
    if not isinstance(part, dict) or depth > 5:
        return {"parts": None}
    selected = {"filename": part["filename"]} if "filename" in part else {}
    if "parts" in part:
        selected["parts"] = ([_attachment_part(child, depth + 1)
                              for child in part["parts"]]
                             if isinstance(part["parts"], list) else None)
    return selected


def _body_part(part, include_data, depth=0):
    if not isinstance(part, dict) or depth > 5:
        return {"parts": None}
    selected = {key: part[key] for key in ("partId", "mimeType", "filename") if key in part}
    if isinstance(part.get("body"), dict):
        selected_body = {"attachmentId": part["body"]["attachmentId"]} if "attachmentId" in part["body"] else {}
        if include_data and "data" in part["body"]:
            selected_body["data"] = part["body"]["data"]
        if "size" in part["body"]:
            selected_body["size"] = part["body"]["size"]
        if selected_body:
            selected["body"] = selected_body
    if "parts" in part:
        selected["parts"] = ([_body_part(child, include_data, depth + 1)
                              for child in part["parts"]]
                             if isinstance(part["parts"], list) else None)
    return selected


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def _invalid_response_code(status: int, headers) -> str:
    status_class = "success" if 200 <= status < 300 else "error"
    encoding = (headers.get("Content-Encoding") or "").strip().casefold() if headers else ""
    if encoding and encoding != "identity":
        return f"transport_encoded_{status_class}"
    content_type = ((headers.get("Content-Type") or "").split(";", 1)[0]
                    .strip().casefold() if headers else "")
    media = ("json" if content_type == "application/json" or content_type.endswith("+json")
             else "html" if content_type == "text/html" else "other")
    return f"transport_invalid_{status_class}_{media}"


def _read_google(url: str, access_token: str) -> tuple[int, dict]:
    request = urllib.request.Request(
        url, headers={"Authorization": "Bearer " + access_token,
                      "Accept": "application/json"}, method="GET")
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=10) as response:
            status, raw, headers = response.status, response.read(1024 * 1024 + 1), response.headers
    except urllib.error.HTTPError as error:
        if error.code in {301, 302, 303, 307, 308}:
            raise GmailTransportError("transport_redirect") from None
        status, raw, headers = error.code, error.read(1024 * 1024 + 1), error.headers
    except (urllib.error.URLError, TimeoutError):
        raise GmailTransportError("transport_network") from None
    if len(raw) > 1024 * 1024:
        raise GmailTransportError("transport_response_too_large")
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError):
        raise GmailTransportError(_invalid_response_code(status, headers)) from None
    if not isinstance(body, dict):
        raise GmailTransportError(_invalid_response_code(status, headers))
    return status, body


class BrokerAuthorizedGmailRead:
    """Only this transport unwraps the broker's token for fixed Gmail GETs."""

    def __init__(self, broker: GoogleOAuthBroker, secret_store,
                 mailbox_bindings: dict[tuple[str, str], bool]):
        if not isinstance(broker, GoogleOAuthBroker):
            raise TypeError("real Google credential broker required")
        self.__broker, self.__secrets = broker, secret_store
        self.__bindings = dict(mailbox_bindings)

    def list_messages(self, request: GmailListRequest, lease: ScopedLeaseV1) -> GmailReply:
        if not isinstance(request, GmailListRequest) or not isinstance(request.params, dict):
            raise CredentialRejected("binding_mismatch")
        params = request.params
        if (set(params) - {"userId", "labelIds", "q", "maxResults", "fields", "pageToken"}
                or set(params) - {"pageToken"} !=
                   {"userId", "labelIds", "q", "maxResults", "fields"}
                or params["userId"] != "me" or params["labelIds"] != ["INBOX"]
                or not isinstance(params["q"], str) or not _WINDOW.fullmatch(params["q"])
                or type(params["maxResults"]) is not int
                or not 1 <= params["maxResults"] <= 50
                or params["fields"] != LIST_FIELDS
                or "pageToken" in params and
                   (not isinstance(params["pageToken"], str)
                    or not 0 < len(params["pageToken"]) <= 2048)):
            raise CredentialRejected("binding_mismatch")
        query = urllib.parse.urlencode({key: value for key, value in params.items()
                                        if key != "userId"}, doseq=True)
        status, body = self._get(_BASE + "?" + query, lease)
        if status == 200:
            body = {key: body[key] for key in ("messages", "nextPageToken") if key in body}
        return GmailReply(status, body)

    def get_message(self, request: GmailGetRequest, lease: ScopedLeaseV1) -> GmailReply:
        if (not isinstance(request, GmailGetRequest)
                or not isinstance(request.message_id, str)
                or not _MESSAGE_ID.fullmatch(request.message_id)
                or not isinstance(request.params, dict)
                or request.params.get("userId") != "me"
                or not (
                    set(request.params) == {"userId", "format", "metadataHeaders", "fields"}
                    and request.params["format"] == "METADATA"
                    and request.params["metadataHeaders"] == list(HEADERS)
                    and request.params["fields"] == GET_FIELDS
                    or set(request.params) == {"userId", "format", "fields"}
                    and request.params["format"] == "FULL"
                    and request.params["fields"] in {
                        GET_ATTACHMENT_FIELDS, GET_ATTACHMENT_STRUCTURE_FIELDS,
                        GET_BODY_STRUCTURE_FIELDS, GET_BODY_TEXT_FIELDS})):
            raise CredentialRejected("binding_mismatch")
        query = urllib.parse.urlencode({key: value for key, value in request.params.items()
                                        if key != "userId"}, doseq=True)
        status, body = self._get(_BASE + "/" + request.message_id + "?" + query, lease)
        if status == 200:
            selected = {key: body[key] for key in ("id", "internalDate", "labelIds")
                        if key in body}
            payload = body.get("payload")
            headers = payload.get("headers") if isinstance(payload, dict) else None
            selected["payload"] = (
                {"headers": [h for h in headers if isinstance(h, dict)
                             and isinstance(h.get("name"), str)
                             and h["name"].casefold() in {"from", "subject"}]}
                if isinstance(headers, list) else {"headers": None})
            if request.params["format"] == "FULL" and isinstance(payload, dict):
                if request.params["fields"] == GET_ATTACHMENT_FIELDS:
                    selected["payload"].update(_attachment_part(payload))
                else:
                    selected["payload"].update(_body_part(
                        payload, request.params["fields"] == GET_BODY_TEXT_FIELDS))
            body = selected
        return GmailReply(status, body)

    def get_attachment(self, message_id: str, attachment_id: str,
                       lease: ScopedLeaseV1) -> GmailReply:
        if (not isinstance(message_id, str) or not _MESSAGE_ID.fullmatch(message_id)
                or not isinstance(attachment_id, str)
                or not _ATTACHMENT_ID.fullmatch(attachment_id)):
            raise CredentialRejected("binding_mismatch")
        status, body = self._get(
            _BASE + "/" + message_id + "/attachments/" + urllib.parse.quote(attachment_id, safe="")
            + "?fields=size,data", lease)
        if status == 200:
            body = {key: body[key] for key in ("size", "data") if key in body}
        return GmailReply(status, body)

    def _get(self, url: str, lease: ScopedLeaseV1) -> tuple[int, dict]:
        if (not isinstance(lease, ScopedLeaseV1) or lease.provider != "google"
                or lease.allowed_binding_ref != GMAIL_BINDING
                or lease.client_binding_ref != self.__broker.client_binding_ref
                or lease.required_scopes != (GMAIL_READ_SCOPE,)
                or self.__bindings.get((lease.account_ref, lease.resource_ref)) is not True):
            raise CredentialRejected("binding_mismatch")
        use = CredentialUseV1(
            credential_ref=lease.credential_ref, local_user_ref=lease.local_user_ref,
            account_ref=lease.account_ref, provider="google",
            client_binding_ref=lease.client_binding_ref,
            provider_binding_ref=GMAIL_BINDING, required_scopes=(GMAIL_READ_SCOPE,),
            resource_ref=lease.resource_ref, tool_call_id=lease.tool_call_id,
            grant_ref=lease.grant_ref, deadline_at=lease.expires_at)
        self._check(lease, use, False)
        try:
            token = self.__secrets.access_token(lease.credential_ref, lease.binding_revision)
        except Exception:
            raise CredentialRejected("credential_unavailable") from None
        try:
            return _read_google(url, token)
        finally:
            self._check(lease, use, True)

    def _check(self, lease: ScopedLeaseV1, use: CredentialUseV1, observed: bool) -> None:
        validation = self.__broker.validate_lease(lease, use)
        if not validation.valid:
            raise CredentialRejected(validation.reason_code or "credential_unavailable",
                                     read_occurred=observed)
