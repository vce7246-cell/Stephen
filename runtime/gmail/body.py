"""One-message, explicitly confirmed Gmail plain-text read."""

import base64
import hashlib
import re
import unicodedata
from datetime import datetime, time, timedelta
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from runtime.approvals import ActionProposal
from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.credentials import CredentialUseV1
from runtime.gmail.integration import GmailCapability, GmailGrantChecker
from runtime.tool_adapters import (AdapterDescriptor, ExternalToolExecutor,
                                   ToolAdapterRegistry)
from runtime.tool_adapters.base import (GrantDecision, ProviderRequest, ProviderResponse,
                                        RuntimeToolInvocationV1)
from runtime.tool_adapters.google_gmail import (
    GET_BODY_STRUCTURE_FIELDS, GET_BODY_TEXT_FIELDS, GET_FIELDS, GMAIL_BINDING,
    GMAIL_READ_SCOPE, HEADERS, LIST_FIELDS, GmailGetRequest, GmailListRequest,
    _message,
)


_REQUEST = re.compile(
    r"(?:读取|读|查看)(?P<clues>.*?)的邮件(?:正文|内容)[？?。！!]?\Z")
_ORDINAL = re.compile(r"第(?P<number>[1-9]\d?)封$")
_CLUE = re.compile(r"(?=来自|主题(?:为|是|包含|含))")

_READ_START = re.compile(r"^(?:请|麻烦)?\s*(?:帮我|给我|我想)?\s*(?:读取|读一下|读|查看|看一下|看看|看下|看|打开)\s*")
_READ_END = re.compile(r"\s*(?:(?:这|那)(?:一)?封\s*)?(?:邮件|信)?(?:的)?(?:正文|全文|原文|内容)?$")
_DAY = re.compile(r"^(?:(?:\d{4}[年./-])?\d{1,2}[月./-]\d{1,2}[日号]?|今天|昨天|前天)\s*")
_MINUTE = re.compile(r"^([01]?\d|2[0-3])\s*[:：点]\s*([0-5]\d)\s*分?(?!\d)\s*")
_SUBJECT_PREFIX = re.compile(r"^(?:主题|标题)\s*(?:包含|含有|含|为|是)?\s*[：:]?\s*")


def _mail_clue(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


class GmailNeedsInput(ValueError):
    pass


def _structure(part):
    if not isinstance(part, dict) or not isinstance(part.get("mimeType"), str):
        raise ValueError("unknown MIME structure")
    body = part.get("body", {})
    if not isinstance(body, dict):
        raise ValueError("unknown MIME structure")
    if part.get("filename") or "attachmentId" in body:
        raise ValueError("mail has attachments")
    children = part.get("parts", [])
    if not isinstance(children, list):
        raise ValueError("unknown MIME structure")
    mime = part["mimeType"].lower()
    if mime.startswith("multipart/"):
        if mime != "multipart/alternative" or not children:
            raise ValueError("unknown MIME structure")
        return (mime, tuple(_structure(child) for child in children))
    if children or mime not in {"text/plain", "text/html"}:
        raise ValueError("mail has non-text parts")
    return (mime, ())


def _plain_text(part):
    if part["mimeType"].lower() == "text/plain":
        data = part.get("body", {}).get("data")
        if not isinstance(data, str) or len(data) > 50000:
            raise ValueError("plain-text body unavailable")
        raw = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
        if len(raw) > 32000:
            raise ValueError("plain-text body too large")
        return raw.decode("utf-8")
    return "\n".join(filter(None, (_plain_text(child) for child in part.get("parts", []))))


def _has_plain(shape):
    return shape[0] == "text/plain" or any(_has_plain(child) for child in shape[1])


def _has_html(shape):
    return shape[0] == "text/html" or any(_has_html(child) for child in shape[1])


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.hidden += 1
        elif not self.hidden and tag in {"p", "div", "br", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"}:
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _body_text(part):
    if part["mimeType"].lower() == "text/plain":
        return _plain_text(part)
    if part["mimeType"].lower() == "text/html":
        raw = _plain_text({**part, "mimeType": "text/plain"})
        parser = _HTMLText()
        parser.feed(raw)
        return "".join(parser.parts)
    return "\n".join(filter(None, (_body_text(child) for child in part.get("parts", []))))


class GmailBodySemantic:
    def prepare(self, call, authorization: GrantDecision, binding, idempotency_key):
        args = call.arguments
        if (binding.binding_id != GMAIL_BINDING or not authorization.credential_ref
                or set(args) != {"account_ref", "mailbox_ref", "window_start", "window_end",
                                    "timezone", "message_ref", "sender", "subject"}
                or not all(isinstance(value, str) and (value or key == "sender")
                           for key, value in args.items())
                or len(args["sender"]) > 120 or len(args["subject"]) > 120
                or not re.fullmatch(r"[0-9a-f]{64}", args["message_ref"])
                or set(call.scope["resources"]) != {args["account_ref"], args["mailbox_ref"]}):
            raise ValueError("invalid Gmail body read")
        start, end = datetime.fromisoformat(args["window_start"]), datetime.fromisoformat(args["window_end"])
        ZoneInfo(args["timezone"])
        if (start.tzinfo is None or end.tzinfo is None or not start < end
                or end - start > timedelta(days=1, hours=1)):
            raise ValueError("invalid Gmail body window")
        return ProviderRequest(binding.binding_id, call.call_id, idempotency_key,
                               (args["account_ref"], args["mailbox_ref"]), dict(args),
                               authorization.credential_ref)

    def normalize(self, call, response):
        if response.status != "success":
            return ToolResultV1(VERSION, call.call_id, call.tool_id, response.status, None,
                                list(response.observed_effects), [], [], {},
                                {"code": response.error_code or "detail_failure"})
        if (not isinstance(response.payload, dict)
                or not isinstance(response.payload.get("text"), str)):
            raise ValueError("invalid Gmail body response")
        return ToolResultV1(VERSION, call.call_id, call.tool_id, "success",
                            {"text": response.payload["text"]}, ["read-external"],
                            [], [], {"private": True})


class GmailBodyProvider:
    def __init__(self, read: GmailCapability):
        self.read = read

    def execute(self, request):
        args, read = request.arguments, self.read
        connection = read.connection
        start = datetime.fromisoformat(args["window_start"])
        end = datetime.fromisoformat(args["window_end"])
        use = CredentialUseV1(
            credential_ref=request.credential_ref, local_user_ref=connection.user_ref,
            account_ref=connection.account_ref, provider="google",
            client_binding_ref=connection.client_binding_ref,
            provider_binding_ref=GMAIL_BINDING, required_scopes=(GMAIL_READ_SCOPE,),
            resource_ref=connection.mailbox_ref, tool_call_id=request.call_id,
            grant_ref=connection.grant_ref, deadline_at=read.broker.now() + timedelta(minutes=5))
        lease = read.broker.acquire(use)
        observed = False
        try:
            query = f"after:{int(start.timestamp())} before:{int(end.timestamp())}"
            page = read.transport.list_messages(GmailListRequest({
                "userId": "me", "labelIds": ["INBOX"], "q": query,
                "maxResults": 50, "fields": LIST_FIELDS}), lease)
            observed = True
            ids = page.body.get("messages", [])
            if (page.status_code != 200 or page.body.get("nextPageToken")
                    or not isinstance(ids, list) or len(ids) > 50):
                raise ValueError("unverified mailbox window")
            matched = [item["id"] for item in ids
                       if isinstance(item, dict) and isinstance(item.get("id"), str)
                       and hashlib.sha256((args["account_ref"] + ":" + item["id"]).encode()
                                          ).hexdigest() == args["message_ref"]]
            if len(matched) != 1:
                raise ValueError("message changed")
            message_id = matched[0]
            metadata = read.transport.get_message(GmailGetRequest(message_id, {
                "userId": "me", "format": "METADATA", "metadataHeaders": list(HEADERS),
                "fields": GET_FIELDS}), lease)
            if metadata.status_code != 200 or metadata.body.get("id") != message_id:
                raise ValueError("message changed")
            normalized = _message(metadata.body, args["account_ref"], start, end,
                                  ZoneInfo(args["timezone"]), "date", args["sender"],
                                  None, False)
            if (normalized is None or normalized["message_ref"] != args["message_ref"]
                    or normalized["subject"] != args["subject"]):
                raise ValueError("message changed")
            structure = read.transport.get_message(GmailGetRequest(message_id, {
                "userId": "me", "format": "FULL", "fields": GET_BODY_STRUCTURE_FIELDS}), lease)
            if structure.status_code != 200 or structure.body.get("id") != message_id:
                raise ValueError("message structure unavailable")
            shape = _structure(structure.body.get("payload"))
            if not (_has_plain(shape) or _has_html(shape)):
                raise ValueError("no readable body")
            body = read.transport.get_message(GmailGetRequest(message_id, {
                "userId": "me", "format": "FULL", "fields": GET_BODY_TEXT_FIELDS}), lease)
            if body.status_code != 200 or body.body.get("id") != message_id:
                raise ValueError("message body unavailable")
            if _structure(body.body.get("payload")) != shape:
                raise ValueError("message structure changed")
            plain = (_plain_text(body.body["payload"]) if _has_plain(shape)
                     else _body_text(body.body["payload"])).strip()
            if not plain:
                raise ValueError("empty plain-text body")
            clean = "".join(char if char in "\n\t" or ord(char) >= 32 else " " for char in plain)
            prefix = f"{args['subject']}｜邮件正文：\n"
            available = max(0, 1700 - len(prefix.encode("utf-8")))
            shown = clean.encode("utf-8")[:available].decode("utf-8", errors="ignore")
            text = prefix + shown
            if len(shown) < len(clean):
                text += "\n正文较长，仅显示部分内容。"
            return ProviderResponse("success", {"text": text}, ("read-external",),
                                    (), (), "no_effect", "google-gmail:confirmed-body-text/v1")
        except ValueError:
            return ProviderResponse("denied", None, ("read-external",) if observed else (),
                                    (), (), "no_effect", error_code="detail_failure")


class GmailBodyAction:
    tool_id = "gmail.body"
    skill = "gmail"
    capability = "gmail-body"
    tool_version = "1.0"

    exact_request = re.compile(r"读取主题为【([^】\r\n]{1,80})】的邮件正文[？?。！!]?")
    selection_summary_prefix = "邮件正文："

    def __init__(self, read: GmailCapability, *, conversational: bool = False, selected_mail=None):
        self.read = read
        self.selected_mail = selected_mail
        self.conversational = conversational
        self.user_ref = read.connection.user_ref
        self.grants = GmailGrantChecker(read.connection, read.skill.executor.grant_checker.active_for)
        registry = ToolAdapterRegistry()
        registry.register(AdapterDescriptor(
            self.tool_id, self.capability, (self.tool_version,), GMAIL_BINDING,
            "1.0", ("read-external",), True), GmailBodySemantic(), GmailBodyProvider(read))
        self.executor = ExternalToolExecutor(registry, self.grants)

    def matches(self, text):
        if self.selected_mail is not None:
            return self.selected_mail() is not None
        if self.conversational:
            return (isinstance(text, str) and _READ_START.match(text.strip()) is not None
                    and any(word in text for word in ("正文", "全文", "原文", "内容", "这封", "那封",
                                                      "这一封", "那一封", "打开")))
        request = (self.read.skill.without_negated_details(
            self.read.skill.without_subject(text)) if isinstance(text, str) else "")
        return "邮件" in request and any(
            word in request for word in ("正文", "内容", "全文", "原文")) and not (
                "附件" in request and "内容" in request)

    def propose(self, text):
        if self.selected_mail is not None:
            selected = self.selected_mail()
            if selected is None:
                raise GmailNeedsInput("未能绑定已选邮件。")
            return self._proposal(selected, ZoneInfo(self.read.connection.timezone), "")
        if self.conversational:
            return self._select_mail(text)
        match = _REQUEST.fullmatch(text.strip()) if isinstance(text, str) else None
        if not match:
            raise GmailNeedsInput("请提供日期、发件人或主题等线索，例如“读取昨天来自Alice的邮件正文”。")
        clues = match.group("clues").strip()
        ordinal_match = _ORDINAL.search(clues)
        ordinal = int(ordinal_match.group("number")) if ordinal_match else None
        if ordinal_match:
            clues = clues[:ordinal_match.start()]
        parts = _CLUE.split(clues)
        day = parts[0].strip().removesuffix("的").strip()
        sender = subject = ""
        for part in parts[1:]:
            if part.startswith("来自") and not sender:
                sender = part[2:].strip().removesuffix("的").strip()
            elif part.startswith("主题") and not subject:
                subject = re.sub(r"^主题(?:为|是|包含|含)", "", part).strip().removesuffix("的").strip()
            else:
                raise GmailNeedsInput("请分别说明日期、发件人或主题线索。")
        if (not (day or sender or subject) or len(sender) > 120 or len(subject) > 120
                or any(ord(char) < 32 or "\u202a" <= char <= "\u202e"
                       or "\u2066" <= char <= "\u2069" for char in sender + subject)):
            raise GmailNeedsInput("请提供日期、发件人或主题等明确线索。")
        if ("来自" in clues and not sender) or ("主题" in clues and not subject):
            raise GmailNeedsInput("请补全发件人或主题线索。")
        zone = ZoneInfo(self.read.connection.timezone)
        try:
            requested = (self.read.skill.requested_date(day, self.read.clock().astimezone(zone).date())
                         if day else None)
        except ValueError:
            requested = None
        if day and requested is None:
            raise GmailNeedsInput("请提供明确的邮件日期。")
        query = ((requested.isoformat() if requested else "最近7天")
                 + (f"来自{sender}" if sender else "")
                 + (f"主题包含{subject}" if subject else "") + "的邮件")
        metadata = self.read.ask(query)
        if metadata.answer is None or not metadata.answer.complete:
            raise GmailNeedsInput("邮件列表不完整，无法安全定位单封邮件。")
        matches = [item for item in metadata.answer.messages
                   if not subject or subject.casefold() in item["subject"].casefold()]
        if not matches:
            raise GmailNeedsInput("没有找到匹配的邮件；请核对日期、发件人或主题线索。")
        if ordinal is None and len(matches) != 1:
            choices = "\n".join(
                f"{index}. {datetime.fromisoformat(item['received_at']).strftime('%m-%d %H:%M')} "
                f"{item['sender_display'][:40]}：{item['subject'][:70]}"
                for index, item in enumerate(matches[:3], 1))
            more = "\n候选超过3封，请增加线索。" if len(matches) > 3 else ""
            raise GmailNeedsInput(f"找到 {len(matches)} 封候选邮件，请选一封：\n{choices}{more}\n"
                                  "回复“第1封”（可将1改为列表编号）。")
        if ordinal is not None and (ordinal > len(matches) or ordinal > 3):
            raise GmailNeedsInput("所选编号不在候选列表中，请核对编号或增加线索。")
        return self._proposal(matches[(ordinal or 1) - 1], zone, sender)

    def _select_mail(self, text):
        if (not self.matches(text) or len(text) > 350
                or any(ord(char) < 32 or "\u202a" <= char <= "\u202e"
                       or "\u2066" <= char <= "\u2069" for char in text)):
            raise GmailNeedsInput("请提供收件时间、发件人或主题里的几个字。")
        zone = ZoneInfo(self.read.connection.timezone)
        today = self.read.clock().astimezone(zone).date()
        quoted = self.exact_request.fullmatch(text.strip())
        clues = quoted[1] if quoted else _READ_START.sub("", text.strip(), count=1).rstrip("？?。！! ")
        if not quoted:
            clues = _READ_END.sub("", clues, count=1).strip()
        date_match = _DAY.match(clues) if not quoted else None
        try:
            day = self.read.skill.requested_date(date_match[0], today) if date_match else None
        except ValueError:
            raise GmailNeedsInput("收件日期无效，请核对日期。") from None
        if day is not None and not today - timedelta(days=7) <= day <= today:
            raise GmailNeedsInput("请提供最近七天内的收件时间。")
        if date_match:
            clues = clues[date_match.end():]
        clock = _MINUTE.match(clues) if not quoted else None
        minute = (int(clock[1]), int(clock[2])) if clock else None
        if clock:
            clues = clues[clock.end():]
        sender = ""
        if clock and len(parts := re.split(r"[：:]", clues, maxsplit=1)) == 2:
            # A pasted list line separates the sender and subject with a colon.
            sender, clues = parts
        elif prefix := re.match(r"^(?:来自|发件人)\s*[：:]?\s*", clues):
            sender, *rest = re.split(r"(?=(?:主题|标题))", clues[prefix.end():], maxsplit=1)
            sender, clues = sender.strip().removesuffix("的"), rest[0] if rest else ""
        sender = _mail_clue(sender)
        subject = clues if quoted else _SUBJECT_PREFIX.sub("", clues)
        subject_only = quoted is not None or subject != clues
        topic = _mail_clue(subject.strip(" 【】「」“”\"'"))
        if not (day or minute or sender or topic):
            raise GmailNeedsInput("请提供收件时间、发件人或主题里的几个字。")
        metadata = self.read.ask(f"{day.isoformat()}的邮件" if day else "最近7天的邮件")
        if metadata.answer is None or not metadata.answer.complete:
            raise GmailNeedsInput("邮件列表不完整，无法安全定位单封邮件。")
        candidates = []
        for item in metadata.answer.messages:
            received = datetime.fromisoformat(item["received_at"])
            if minute and (received.hour, received.minute) != minute:
                continue
            display_sender = _mail_clue(item["sender_display"])
            if sender in display_sender and (topic in _mail_clue(item["subject"])
                                             or (not subject_only and not sender and topic in display_sender)):
                candidates.append(item)
        if len(candidates) != 1:
            raise GmailNeedsInput("这些线索对应多封邮件，请再加一个收件时间或主题关键词。" if candidates else
                                  "没有找到符合线索的邮件。可以补充收件时间、发件人或主题里的几个字。")
        return self._proposal(candidates[0], zone, "")

    def _proposal(self, selected, zone, sender):
        received = datetime.fromisoformat(selected["received_at"])
        requested = received.date()
        full_subject = selected["subject"]
        start = datetime.combine(requested, time.min, zone)
        args = {"account_ref": self.read.connection.account_ref,
                "mailbox_ref": self.read.connection.mailbox_ref,
                "window_start": start.isoformat(),
                "window_end": datetime.combine(requested + timedelta(days=1), time.min, zone).isoformat(),
                "timezone": zone.key, "message_ref": selected["message_ref"],
                "sender": sender, "subject": full_subject}
        if self.conversational:
            return ActionProposal(self.tool_id, args, self.selection_summary_prefix + full_subject
                                  + f"\n{received:%m-%d %H:%M} · {selected['sender_display']}")
        return ActionProposal(self.tool_id, args,
                              f"仅读取 {requested.isoformat()} 来自 {selected['sender_display']}、主题「{full_subject}」的"
                              "单封正文文本；仅当次回复，不保留正文")

    def authorized(self, proposal):
        connection = self.read.connection
        return (proposal.action_name == self.tool_id
                and (not self.conversational or
                     proposal.summary.split("\n", 1)[0] ==
                     self.selection_summary_prefix + proposal.arguments["subject"])
                and self.grants.active_for(connection.grant_ref, connection.user_ref,
                                           connection.account_ref, connection.mailbox_ref))

    def build_invocation(self, proposal, approval_id):
        if not self.authorized(proposal):
            raise PermissionError("Gmail Grant unavailable")
        connection = self.read.connection
        call = ToolCallV1(VERSION, approval_id, self.tool_id, self.skill,
                          "confirmed single-message plain-text read", dict(proposal.arguments),
                          {"resources": [connection.account_ref, connection.mailbox_ref]},
                          "sensitive", "high", ["read-external"],
                          {"grant_id": connection.grant_ref, "user_ref": connection.user_ref})
        return RuntimeToolInvocationV1(
            VERSION, f"interactive:{approval_id}", f"interactive:{approval_id}",
            self.skill, approval_id, call)
