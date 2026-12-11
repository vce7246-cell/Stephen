"""Explicitly confirmed, bounded single-attachment text extraction."""

import base64
import hashlib
import io
import re
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from runtime.approvals import ActionProposal
from runtime.credentials import CredentialUseV1
from runtime.gmail.body import GmailBodyAction, GmailBodySemantic, GmailNeedsInput
from runtime.tool_adapters import AdapterDescriptor, ExternalToolExecutor, ToolAdapterRegistry
from runtime.tool_adapters.base import ProviderRequest, ProviderResponse
from runtime.tool_adapters.google_gmail import (
    GET_ATTACHMENT_STRUCTURE_FIELDS, GET_FIELDS, GMAIL_BINDING, GMAIL_READ_SCOPE,
    HEADERS, LIST_FIELDS, GmailGetRequest, GmailListRequest, _clean, _message,
)


_REQUEST = re.compile(
    r"(?:读取|读|查看)(?P<clues>.*?)的邮件(?:中的)?"
    r"(?:(?:第(?P<before>[1-9]\d?)个)?附件(?:第(?P<after>[1-9]\d?)个)?"
    r"(?:[“\"](?P<filename>[^”\"]+)[”\"])?|附件)内容[？?。！!]?\Z")
_MAX_BYTES = 512 * 1024
_MIME = {"text/plain", "application/pdf",
         "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


def _parts(part, depth=0):
    if not isinstance(part, dict) or depth > 5 or not isinstance(part.get("mimeType"), str):
        raise ValueError("unknown attachment structure")
    body = part.get("body", {})
    if not isinstance(body, dict):
        raise ValueError("unknown attachment structure")
    found = [(_clean(part["filename"], 120), part["mimeType"].lower(), body)] if isinstance(
        part.get("filename"), str) and part["filename"].strip() else []
    children = part.get("parts", [])
    if not isinstance(children, list) or part["mimeType"].lower().startswith("multipart/") and not children:
        raise ValueError("unknown attachment structure")
    for child in children:
        found.extend(_parts(child, depth + 1))
    return found


def _extract(raw, mime):
    if mime == "text/plain":
        return raw.decode("utf-8")
    if mime == "application/pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw), strict=True)
        if reader.is_encrypted or len(reader.pages) > 10:
            raise ValueError("unsupported PDF")
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    if mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        from docx import Document
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if len(archive.infolist()) > 100 or sum(item.file_size for item in archive.infolist()) > 2 * 1024 * 1024:
                raise ValueError("document too large")
        document = Document(io.BytesIO(raw))
        return "\n".join(paragraph.text for paragraph in document.paragraphs)
    raise ValueError("unsupported attachment type")


class GmailAttachmentSemantic(GmailBodySemantic):
    def prepare(self, call, authorization, binding, idempotency_key):
        args = call.arguments
        if (set(args) != {"account_ref", "mailbox_ref", "window_start", "window_end",
                          "timezone", "message_ref", "sender", "subject",
                          "filename", "attachment_ordinal"}
                or not isinstance(args["filename"], str) or not args["filename"]
                or len(args["filename"]) > 120
                or _clean(args["filename"], 120) != args["filename"]
                or type(args["attachment_ordinal"]) is not int
                or not 1 <= args["attachment_ordinal"] <= 50):
            raise ValueError("invalid attachment selection")
        base = {key: value for key, value in args.items()
                if key not in {"filename", "attachment_ordinal"}}
        super().prepare(replace(call, arguments=base), authorization, binding, idempotency_key)
        return ProviderRequest(binding.binding_id, call.call_id, idempotency_key,
                               (args["account_ref"], args["mailbox_ref"]), dict(args),
                               authorization.credential_ref)


class GmailAttachmentProvider:
    def __init__(self, read):
        self.read = read

    def execute(self, request):
        args, read = request.arguments, self.read
        connection = read.connection
        start, end = datetime.fromisoformat(args["window_start"]), datetime.fromisoformat(args["window_end"])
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
            page = read.transport.list_messages(GmailListRequest({
                "userId": "me", "labelIds": ["INBOX"],
                "q": f"after:{int(start.timestamp())} before:{int(end.timestamp())}",
                "maxResults": 50, "fields": LIST_FIELDS}), lease)
            observed = True
            ids = page.body.get("messages", [])
            if (page.status_code != 200 or page.body.get("nextPageToken")
                    or not isinstance(ids, list) or len(ids) > 50):
                raise ValueError("unverified mailbox window")
            matches = [item["id"] for item in ids if isinstance(item, dict)
                       and isinstance(item.get("id"), str)
                       and hashlib.sha256((args["account_ref"] + ":" + item["id"]).encode()
                                          ).hexdigest() == args["message_ref"]]
            if len(matches) != 1:
                raise ValueError("message changed")
            message_id = matches[0]
            metadata = read.transport.get_message(GmailGetRequest(message_id, {
                "userId": "me", "format": "METADATA", "metadataHeaders": list(HEADERS),
                "fields": GET_FIELDS}), lease)
            if metadata.status_code != 200 or metadata.body.get("id") != message_id:
                raise ValueError("message changed")
            normalized = _message(metadata.body, args["account_ref"], start, end,
                                  ZoneInfo(args["timezone"]), "date", args["sender"], None, False)
            if (normalized is None or normalized["message_ref"] != args["message_ref"]
                    or normalized["subject"] != args["subject"]):
                raise ValueError("message changed")
            structure = read.transport.get_message(GmailGetRequest(message_id, {
                "userId": "me", "format": "FULL", "fields": GET_ATTACHMENT_STRUCTURE_FIELDS}), lease)
            if structure.status_code != 200 or structure.body.get("id") != message_id:
                raise ValueError("attachment structure unavailable")
            parts = _parts(structure.body.get("payload"))
            index = args["attachment_ordinal"] - 1
            if index >= len(parts) or parts[index][0] != args["filename"]:
                raise ValueError("attachment changed")
            filename, mime, body = parts[index]
            attachment_id, size = body.get("attachmentId"), body.get("size")
            if (mime not in _MIME or not isinstance(attachment_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9._~-]{1,2048}", attachment_id)
                    or type(size) is not int or not 0 < size <= _MAX_BYTES):
                raise ValueError("unsupported attachment")
            result = read.transport.get_attachment(message_id, attachment_id, lease)
            encoded = result.body.get("data")
            if (result.status_code != 200 or result.body.get("size") != size
                    or not isinstance(encoded, str) or len(encoded) > 700000):
                raise ValueError("attachment unavailable")
            raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
            if len(raw) != size:
                raise ValueError("attachment size changed")
            try:
                text = _extract(raw, mime).strip()
            except Exception as error:
                raise ValueError("attachment text extraction failed") from error
            if not text:
                raise ValueError("attachment has no extractable text")
            prefix = f"{filename}｜附件内容：\n"
            shown = text.encode("utf-8")[:max(0, 1700 - len(prefix.encode("utf-8")))].decode(
                "utf-8", errors="ignore")
            return ProviderResponse("success", {"text": prefix + shown + (
                "\n内容较长，仅显示部分。" if len(shown) < len(text) else "")},
                ("read-external",), (), (), "no_effect", "google-gmail:confirmed-attachment/v1")
        except (ValueError, UnicodeError, zipfile.BadZipFile):
            return ProviderResponse("denied", None, ("read-external",) if observed else (),
                                    (), (), "no_effect", error_code="detail_failure")


class GmailAttachmentAction(GmailBodyAction):
    tool_id = "gmail.attachment"
    capability = "gmail-attachment"

    def __init__(self, read):
        self.read = read
        self.conversational = False
        self.user_ref = read.connection.user_ref
        self.grants = read.skill.executor.grant_checker
        registry = ToolAdapterRegistry()
        registry.register(AdapterDescriptor(
            self.tool_id, self.capability, (self.tool_version,), GMAIL_BINDING,
            "1.0", ("read-external",), True), GmailAttachmentSemantic(),
            GmailAttachmentProvider(read))
        self.executor = ExternalToolExecutor(registry, self.grants)

    def matches(self, text):
        request = (self.read.skill.without_negated_details(
            self.read.skill.without_subject(text)) if isinstance(text, str) else "")
        return "邮件" in request and "附件" in request and "内容" in request

    def propose(self, text):
        match = _REQUEST.fullmatch(text.strip()) if isinstance(text, str) else None
        if not match:
            raise GmailNeedsInput("请说明邮件线索及附件，例如“读取昨天来自Alice的邮件附件内容”。")
        clues = match.group("clues").strip()
        try:
            message = GmailBodyAction(self.read).propose(f"读取{clues}的邮件正文")
        except GmailNeedsInput as error:
            if "候选邮件" in str(error):
                raise GmailNeedsInput(str(error).split("\n回复“", 1)[0]
                                      + "\n回复“第1封”（可将1改为列表编号），然后选择附件。") from None
            raise
        args = dict(message.arguments)
        day = datetime.fromisoformat(args["window_start"]).date().isoformat()
        filenames = self.read.ask(f"{day}的附件文件邮件")
        if filenames.answer is None or not filenames.answer.complete:
            raise GmailNeedsInput("附件列表不完整，无法安全选择附件。")
        selected = [item for item in filenames.answer.messages
                    if item["message_ref"] == args["message_ref"]]
        if len(selected) != 1:
            raise GmailNeedsInput("该邮件没有可选择的附件文件名。")
        names = selected[0]["attachment_filenames"]
        ordinal = int(match.group("before") or match.group("after") or 0)
        filename = match.group("filename")
        if filename:
            positions = [index for index, name in enumerate(names, 1) if name == filename]
            if len(positions) != 1:
                raise GmailNeedsInput("附件文件名未唯一匹配，请使用附件编号。")
            ordinal = positions[0]
        if not ordinal and len(names) == 1:
            ordinal = 1
        if not ordinal:
            choices = "\n".join(f"{index}. {name[:70]}" for index, name in enumerate(names[:3], 1))
            more = "附件超过3个，请按文件名进一步指定。\n" if len(names) > 3 else ""
            raise GmailNeedsInput(f"该邮件有 {len(names)} 个附件，请选一个：\n{choices}\n"
                                  f"{more}回复“第1个附件”（将1改为所选编号）。")
        if ordinal > len(names) or ordinal > 50:
            raise GmailNeedsInput("附件编号不在列表中，请核对。")
        args.update(filename=names[ordinal - 1], attachment_ordinal=ordinal)
        return ActionProposal(self.tool_id, args,
                              f"仅读取 {day} 主题「{args['subject']}」的附件「{args['filename']}」"
                              "的单个文件内容；仅当次回复，不保留内容")
