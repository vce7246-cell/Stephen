"""Bounded Gmail mail-list and attachment-filename provider; no body reads."""

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.credentials import CredentialRejected, CredentialUseV1, ScopedLeaseV1
from runtime.tool_adapters.base import (AdapterDescriptor, GrantDecision, ProviderRequest,
                                        ProviderResponse)


GMAIL_BINDING = "google-gmail-messages-read/v1"
GMAIL_READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
LIST_FIELDS = "nextPageToken,messages(id),resultSizeEstimate"
GET_FIELDS = "id,internalDate,labelIds,payload(headers)"
GET_ATTACHMENT_FIELDS = (
    "id,internalDate,labelIds,payload(headers,filename,parts(filename,parts(filename,"
    "parts(filename,parts(filename,parts(filename))))))"
)
GET_BODY_STRUCTURE_FIELDS = (
    "id,payload(mimeType,filename,parts(mimeType,filename,parts(mimeType,filename,"
    "parts(mimeType,filename,parts(mimeType,filename,parts(mimeType,filename))))))"
).replace("filename", "filename,body(attachmentId)")
GET_BODY_TEXT_FIELDS = GET_BODY_STRUCTURE_FIELDS.replace(
    "body(attachmentId)", "body(attachmentId,data)")
GET_ATTACHMENT_STRUCTURE_FIELDS = GET_BODY_STRUCTURE_FIELDS.replace(
    "mimeType,filename", "partId,mimeType,filename").replace(
    "body(attachmentId)", "body(attachmentId,size)")
HEADERS = ("From", "Subject")
_SAFE_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f‪-‮⁦-⁩]")


def gmail_window(arguments: dict) -> tuple[datetime, datetime, ZoneInfo]:
    if set(arguments) != {"account_ref", "mailbox_ref", "window_start", "window_end",
                          "display_timezone", "selection", "sender_filter",
                          "subject_filter", "include_attachments", "max_results"}:
        raise ValueError("invalid Gmail arguments")
    if (not all(isinstance(arguments[key], str) and arguments[key] for key in
                ("account_ref", "mailbox_ref", "window_start", "window_end",
                 "display_timezone")) or arguments["selection"] not in {
                     "inbox", "important", "unread", "sender", "date", "attachment", "subject"}
            or arguments["subject_filter"] is not None and (
                not isinstance(arguments["subject_filter"], str)
                or not arguments["subject_filter"].strip()
                or len(arguments["subject_filter"]) > 80
                or _SAFE_TEXT.search(arguments["subject_filter"]))
            or arguments["selection"] == "subject" and not arguments["subject_filter"]
            or type(arguments["include_attachments"]) is not bool
            or arguments["selection"] == "attachment" and not arguments["include_attachments"]
            or arguments["sender_filter"] is not None and (
                not isinstance(arguments["sender_filter"], str)
                or not arguments["sender_filter"].strip()
                or len(arguments["sender_filter"]) > 120
                or any(ord(char) < 32 for char in arguments["sender_filter"]))
            or arguments["selection"] == "sender" and not arguments["sender_filter"]
            or type(arguments["max_results"]) is not int
            or not 1 <= arguments["max_results"] <= 50):
        raise ValueError("invalid Gmail read selection")
    start, end = (datetime.fromisoformat(arguments[key]) for key in
                  ("window_start", "window_end"))
    if (start.tzinfo is None or end.tzinfo is None or start.utcoffset() is None
            or end.utcoffset() is None or not start < end
            or end - start > timedelta(days=7)):
        raise ValueError("invalid Gmail window")
    return start, end, ZoneInfo(arguments["display_timezone"])


@dataclass(frozen=True)
class GmailListRequest:
    params: dict[str, Any]


@dataclass(frozen=True)
class GmailGetRequest:
    message_id: str
    params: dict[str, Any]


@dataclass(frozen=True)
class GmailReply:
    status_code: int
    body: dict[str, Any]


class GmailTransportError(OSError):
    CODES = frozenset({
        "transport_redirect", "transport_network", "transport_response_too_large",
    } | {f"transport_invalid_{status}_{media}"
         for status in ("success", "error") for media in ("json", "html", "other")}
      | {f"transport_encoded_{status}" for status in ("success", "error")})

    def __init__(self, code: str):
        if code not in self.CODES:
            raise ValueError("invalid Gmail transport error code")
        self.code = code
        super().__init__(code)


class GmailMetadataTransport(Protocol):
    """Authenticated IO boundary; implementation must validate lease and allowlisted GETs."""
    def list_messages(self, request: GmailListRequest, lease: ScopedLeaseV1) -> GmailReply: ...
    def get_message(self, request: GmailGetRequest, lease: ScopedLeaseV1) -> GmailReply: ...
    def get_attachment(self, message_id: str, attachment_id: str,
                       lease: ScopedLeaseV1) -> GmailReply: ...


class GoogleGmailReadSemanticAdapter:
    def prepare(self, call: ToolCallV1, authorization: GrantDecision,
                binding: AdapterDescriptor, idempotency_key: str) -> ProviderRequest:
        gmail_window(call.arguments)
        account, mailbox = call.arguments["account_ref"], call.arguments["mailbox_ref"]
        if (binding.binding_id != GMAIL_BINDING or not authorization.credential_ref
                or set(call.scope["resources"]) != {account, mailbox}):
            raise ValueError("unapproved Gmail binding")
        return ProviderRequest(binding.binding_id, call.call_id, idempotency_key,
                               (account, mailbox), dict(call.arguments),
                               authorization.credential_ref)

    def normalize(self, call: ToolCallV1, response: ProviderResponse) -> ToolResultV1:
        if response.status in {"error", "denied"}:
            return ToolResultV1(VERSION, call.call_id, call.tool_id, response.status, None,
                                list(response.observed_effects), [], [],
                                {"provider": "google-gmail"},
                                {"code": response.error_code or "provider_unverified"})
        payload = response.payload
        if (response.status not in {"success", "partial"} or not isinstance(payload, dict)
                or not isinstance(payload.get("messages"), list)
                or type(payload.get("candidates_checked")) is not int
                or payload["candidates_checked"] < 0
                or type(payload.get("complete")) is not bool
                or (response.status == "success") != payload["complete"]):
            raise ValueError("invalid Gmail provider response")
        data = {**call.arguments, "schema": "gmail-read-result-v1",
                "messages": payload["messages"], "complete": payload["complete"],
                "candidates_checked": payload["candidates_checked"],
                "observed_at": payload["observed_at"]}
        if not payload["complete"]:
            data["incomplete_reason"] = payload["incomplete_reason"]
        return ToolResultV1(VERSION, call.call_id, call.tool_id, response.status, data,
                            list(response.observed_effects), [], [],
                            {"provider": "google-gmail", "complete": payload["complete"]})


def _error(reply: GmailReply) -> tuple[str, str]:
    if reply.status_code == 401:
        return "denied", "reauth_required"
    if reply.status_code == 403:
        errors = reply.body.get("error", {}) if isinstance(reply.body, dict) else {}
        reasons = errors.get("errors", []) if isinstance(errors, dict) else []
        reason = reasons[0].get("reason") if reasons and isinstance(reasons[0], dict) else None
        if reason in {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}:
            return "error", "provider_quota"
        return "denied", "insufficient_scope"
    if reply.status_code == 429:
        return "error", "provider_quota"
    if reply.status_code == 400:
        return "error", "provider_bad_request"
    if reply.status_code == 404:
        return "error", "provider_not_found"
    if reply.status_code >= 500:
        return "error", "provider_server_error"
    return "error", "provider_http_error"


def _clean(value: str, limit: int) -> str:
    return " ".join(_SAFE_TEXT.sub(" ", value).split())[:limit]


def _filenames(part: dict, depth: int = 0) -> list[str]:
    if not isinstance(part, dict) or depth > 5:
        raise ValueError("invalid Gmail attachment metadata")
    filename = part.get("filename", "")
    children = part.get("parts", [])
    if not isinstance(filename, str) or not isinstance(children, list):
        raise ValueError("invalid Gmail attachment metadata")
    names = [_clean(filename, 120)] if filename.strip() else []
    for child in children:
        names.extend(_filenames(child, depth + 1))
    return [name for name in names if name]


def _message(body: dict, account: str, start: datetime, end: datetime,
             zone: ZoneInfo, selection: str, sender_filter: str | None,
             subject_filter: str | None, include_attachments: bool) -> dict | None:
    if (not isinstance(body, dict) or not isinstance(body.get("id"), str)
            or not isinstance(body.get("labelIds"), list)
            or not all(isinstance(label, str) for label in body["labelIds"])
            or not isinstance(body.get("payload"), dict)
            or not isinstance(body["payload"].get("headers"), list)):
        raise ValueError("invalid Gmail metadata")
    labels = set(body["labelIds"])
    if ("INBOX" not in labels
            or selection == "important" and not labels.intersection({"IMPORTANT", "STARRED"})
            or selection == "unread" and "UNREAD" not in labels):
        return None
    received = datetime.fromtimestamp(int(body["internalDate"]) / 1000, timezone.utc)
    if not start <= received < end:
        return None
    headers = body["payload"]["headers"]
    if any(not isinstance(h, dict) or not isinstance(h.get("name"), str)
           or not isinstance(h.get("value"), str) for h in headers):
        raise ValueError("invalid Gmail headers")
    allowed = {h["name"].casefold(): h["value"] for h in headers
               if h["name"].casefold() in {"from", "subject"}}
    sender_name = parseaddr(allowed.get("from", ""))[0]
    sender_address = parseaddr(allowed.get("from", ""))[1]
    if sender_filter and sender_filter.casefold() not in {
            sender_name.casefold(), sender_address.casefold()}:
        return None
    if subject_filter and subject_filter.casefold() not in allowed.get("subject", "").casefold():
        return None
    filenames = _filenames(body["payload"]) if include_attachments else []
    if include_attachments and not filenames:
        return None
    message = {"message_ref": hashlib.sha256(f"{account}:{body['id']}".encode()).hexdigest(),
            "received_at": received.astimezone(zone).isoformat(),
            "sender_display": _clean(sender_name, 80) or "未知发件人",
            "subject": _clean(allowed.get("subject", ""), 120) or "（无主题）",
            "unread": "UNREAD" in labels,
            "importance_reason": ("important" if "IMPORTANT" in labels else
                                  "starred" if "STARRED" in labels else None)}
    if include_attachments:
        message["attachment_filenames"] = filenames
    return message


class GoogleGmailProvider:
    def __init__(self, broker, transport: GmailMetadataTransport, bindings: dict,
                 *, user_ref: str, grant_ref: str, client_binding_ref: str):
        self.broker, self.transport, self.bindings = broker, transport, dict(bindings)
        self.user_ref, self.grant_ref = user_ref, grant_ref
        self.client_binding_ref = client_binding_ref

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        if request.binding_id != GMAIL_BINDING or not request.credential_ref:
            raise ValueError("invalid Gmail binding")
        start, end, zone = gmail_window(request.arguments)
        account, mailbox = request.resources
        if ((account, mailbox) not in self.bindings
                or (account, mailbox) != (request.arguments["account_ref"],
                                          request.arguments["mailbox_ref"])):
            raise ValueError("unbound mailbox")
        use = CredentialUseV1(
            credential_ref=request.credential_ref, local_user_ref=self.user_ref,
            account_ref=account, provider="google", client_binding_ref=self.client_binding_ref,
            provider_binding_ref=GMAIL_BINDING, required_scopes=(GMAIL_READ_SCOPE,),
            resource_ref=mailbox, tool_call_id=request.call_id, grant_ref=self.grant_ref,
            deadline_at=self.broker.now() + timedelta(minutes=5))
        lease = self.broker.acquire(use)
        messages: list[dict] = []
        seen_ids: set[str] = set()
        seen_pages: set[str] = set()
        page_token = None
        observed = False
        for _ in range(3):
            self._check(lease, use, observed)
            query = f"after:{int(start.timestamp())} before:{int(end.timestamp())}"
            if request.arguments["selection"] == "unread":
                query += " is:unread"
            params = {"userId": "me", "labelIds": ["INBOX"], "q": query,
                      "maxResults": request.arguments["max_results"], "fields": LIST_FIELDS}
            if page_token:
                params["pageToken"] = page_token
            try:
                reply = self.transport.list_messages(GmailListRequest(params), lease)
            except CredentialRejected:
                raise
            except GmailTransportError as error:
                return self._failure(error.code, "error", messages, observed,
                                     page_token is not None)
            except OSError:
                return self._failure("transport_unavailable", "error", messages, observed,
                                     page_token is not None)
            except Exception:
                return self._failure("provider_unavailable", "error", messages, observed,
                                     page_token is not None)
            observed = True
            self._check(lease, use, observed)
            if not isinstance(reply, GmailReply) or not isinstance(reply.body, dict):
                return self._failure("provider_unverified", "error", messages, observed)
            if reply.status_code != 200:
                status, code = _error(reply)
                return self._failure(code, status, messages, observed,
                                     page_token is not None and status == "error")
            ids = reply.body.get("messages", [])
            if (not isinstance(ids, list) or len(ids) > request.arguments["max_results"]
                    or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                           or not item["id"] for item in ids)):
                return self._failure("provider_unverified", "error", messages, observed)
            for item in ids:
                message_id = item["id"]
                if message_id in seen_ids:
                    continue
                seen_ids.add(message_id)
                if len(seen_ids) > request.arguments["max_results"]:
                    return self._result("partial", messages, "message_limit")
                self._check(lease, use, observed)
                try:
                    params = {"userId": "me", "format": "METADATA",
                              "metadataHeaders": list(HEADERS), "fields": GET_FIELDS}
                    if request.arguments["include_attachments"]:
                        params = {"userId": "me", "format": "FULL",
                                  "fields": GET_ATTACHMENT_FIELDS}
                    detail = self.transport.get_message(GmailGetRequest(message_id, params), lease)
                except CredentialRejected:
                    raise
                except Exception:
                    return self._failure("detail_failure", "error", messages, observed, True)
                self._check(lease, use, True)
                if not isinstance(detail, GmailReply) or not isinstance(detail.body, dict):
                    return self._failure("detail_failure", "error", messages, True, True)
                if detail.status_code != 200:
                    status, code = _error(detail)
                    if status == "denied":
                        return self._failure(code, status, [], True)
                    return self._failure(code, status, messages, True, True)
                try:
                    if detail.body.get("id") != message_id:
                        raise ValueError("message mismatch")
                    normalized = _message(detail.body, account, start, end, zone,
                                          request.arguments["selection"],
                                          request.arguments["sender_filter"],
                                          request.arguments["subject_filter"],
                                          request.arguments["include_attachments"])
                except (ValueError, TypeError, KeyError, OverflowError):
                    return self._failure("detail_failure", "error", messages, True, True)
                if normalized is not None:
                    messages.append(normalized)
            page_token = reply.body.get("nextPageToken")
            if page_token is None:
                return self._result("success", messages, candidates_checked=len(seen_ids))
            if not isinstance(page_token, str) or not page_token or page_token in seen_pages:
                return self._failure("provider_unverified", "error", messages, True)
            seen_pages.add(page_token)
        return self._result("partial", messages, "page_limit")

    def _check(self, lease, use, observed):
        validation = self.broker.validate_lease(lease, use)
        if not validation.valid:
            raise CredentialRejected(validation.reason_code or "credential_unavailable",
                                     read_occurred=observed)

    def _result(self, status, messages, reason=None, candidates_checked=0):
        payload = {"messages": sorted(messages, key=lambda m: m["received_at"], reverse=True),
                   "complete": status == "success",
                   "candidates_checked": candidates_checked,
                   "observed_at": self.broker.now().astimezone(timezone.utc).isoformat()}
        if reason:
            payload["incomplete_reason"] = reason
        return ProviderResponse(status, payload, ("read-external",), (), (), "no_effect",
                                "google-gmail:messages.metadata/v1")

    def _failure(self, code, status, messages, observed, force_partial=False):
        if force_partial or messages:
            return self._result("partial", messages, code)
        return ProviderResponse(status, None, ("read-external",) if observed else (),
                                (), (), "no_effect", error_code=code)
