"""Authenticated WeCom self-built application text callback adapter."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Mapping, Protocol

from runtime.conversation.contracts import ConversationMessage, ConversationResponse


class WeComCallbackError(ValueError):
    """Invalid or unauthenticated callback; contains no request contents."""


class WeComUnsupportedMessage(WeComCallbackError):
    """Authenticated callback type outside this text-only adapter."""


@dataclass(frozen=True)
class WeComConfig:
    corp_id: str
    agent_id: int
    callback_token: str
    encoding_aes_key: str
    corp_secret: str
    sender_users: Mapping[str, str]

    def __post_init__(self):
        if (not isinstance(self.corp_id, str) or not self.corp_id
                or type(self.agent_id) is not int or self.agent_id <= 0
                or not isinstance(self.callback_token, str) or not self.callback_token
                or not isinstance(self.corp_secret, str) or not self.corp_secret
                or not isinstance(self.sender_users, Mapping) or not self.sender_users):
            raise ValueError("incomplete WeCom configuration")
        if not isinstance(self.encoding_aes_key, str) or len(self.encoding_aes_key) != 43:
            raise ValueError("invalid WeCom AES key")
        try:
            key = base64.b64decode(self.encoding_aes_key + "=", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("invalid WeCom AES key") from exc
        if len(self.encoding_aes_key) != 43 or len(key) != 32:
            raise ValueError("invalid WeCom AES key")
        if any(not sender or not user for sender, user in self.sender_users.items()):
            raise ValueError("invalid WeCom sender binding")
        object.__setattr__(self, "sender_users", MappingProxyType(dict(self.sender_users)))

    @classmethod
    def from_environment(cls) -> "WeComConfig":
        """Explicit opt-in to process-local deployment secrets; never log values."""
        try:
            return cls(
                os.environ["WECOM_CORP_ID"], int(os.environ["WECOM_AGENT_ID"]),
                os.environ["WECOM_CALLBACK_TOKEN"], os.environ["WECOM_ENCODING_AES_KEY"],
                os.environ["WECOM_CORP_SECRET"],
                json.loads(os.environ["WECOM_SENDER_USERS_JSON"]))
        except (KeyError, ValueError, TypeError) as exc:
            raise ValueError("WeCom environment configuration unavailable") from None


class WeComCrypto:
    def __init__(self, config: WeComConfig):
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError as exc:
            raise RuntimeError("WeCom callback requires cryptography") from exc
        self.cipher, self.aes, self.cbc = Cipher, algorithms.AES, modes.CBC
        self.token = config.callback_token
        self.key = base64.b64decode(config.encoding_aes_key + "=")
        self.corp_id = config.corp_id.encode("utf-8")

    def decrypt(self, signature: str, timestamp: str, nonce: str,
                encrypted: str) -> bytes:
        if (not all(isinstance(item, str) and item for item in
                    (signature, timestamp, nonce, encrypted))
                or not timestamp.isdecimal() or len(timestamp) > 16
                or len(nonce) > 128 or len(encrypted) > 90000):
            raise WeComCallbackError("invalid callback metadata")
        digest = hashlib.sha1("".join(sorted((self.token, timestamp, nonce,
                                               encrypted))).encode("utf-8")).hexdigest()
        if not hmac.compare_digest(digest, signature):
            raise WeComCallbackError("invalid callback signature")
        try:
            data = base64.b64decode(encrypted, validate=True)
            if not data or len(data) % 16:
                raise ValueError("invalid ciphertext size")
            decryptor = self.cipher(self.aes(self.key), self.cbc(self.key[:16])).decryptor()
            plain = decryptor.update(data) + decryptor.finalize()
            pad = plain[-1]
            if not 1 <= pad <= 32 or plain[-pad:] != bytes([pad]) * pad:
                raise ValueError("invalid padding")
            plain = plain[:-pad]
            length = struct.unpack("!I", plain[16:20])[0]
            if length > 65536 or len(plain) < 20 + length:
                raise ValueError("invalid message length")
            payload = plain[20:20 + length]
            if not hmac.compare_digest(plain[20 + length:], self.corp_id):
                raise ValueError("wrong receiving corporation")
            return payload
        except (ValueError, IndexError, struct.error, binascii.Error) as exc:
            raise WeComCallbackError("invalid encrypted callback") from None


def _xml(raw: bytes) -> ET.Element:
    if (not raw or len(raw) > 65536 or b"<!DOCTYPE" in raw.upper()
            or b"<!ENTITY" in raw.upper()):
        raise WeComCallbackError("invalid callback XML")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise WeComCallbackError("invalid callback XML") from None
    if root.tag != "xml":
        raise WeComCallbackError("invalid callback XML")
    return root


def _field(root: ET.Element, name: str) -> str:
    nodes = root.findall(name)
    if len(nodes) != 1 or not nodes[0].text:
        raise WeComCallbackError("missing callback field")
    return nodes[0].text


@dataclass(frozen=True)
class VerifiedWeComText:
    message_id: str
    sender_ref: str
    text: str
    received_at: str
    created_at: int | None = None


class WeComOutbound(Protocol):
    def send_text(self, sender_ref: str, text: str) -> None: ...


class WeComAdapter:
    channel = "wecom"

    def __init__(self, config: WeComConfig, outbound: WeComOutbound):
        self.config = config
        self.crypto = WeComCrypto(config)
        self.outbound = outbound

    def verify_url(self, query: Mapping[str, str]) -> bytes:
        try:
            encrypted = query["echostr"]
            return self.crypto.decrypt(query["msg_signature"], query["timestamp"],
                                       query["nonce"], encrypted)
        except KeyError as exc:
            raise WeComCallbackError("missing callback parameter") from None

    def decode_callback(self, query: Mapping[str, str], body: bytes) -> VerifiedWeComText:
        if len(body) > 65536:
            raise WeComCallbackError("callback too large")
        try:
            outer = _xml(body)
            encrypted = _field(outer, "Encrypt")
            plain = self.crypto.decrypt(query["msg_signature"], query["timestamp"],
                                        query["nonce"], encrypted)
            inner = _xml(plain)
            if (_field(inner, "ToUserName") != self.config.corp_id
                    or int(_field(inner, "AgentID")) != self.config.agent_id):
                raise WeComCallbackError("unsupported callback message")
            if _field(inner, "MsgType") != "text":
                raise WeComUnsupportedMessage("non-text WeCom callback")
            sender = _field(inner, "FromUserName")
            if sender not in self.config.sender_users:
                raise WeComCallbackError("unknown WeCom sender")
            created = int(_field(inner, "CreateTime"))
            received_at = datetime.fromtimestamp(created, timezone.utc).isoformat()
            return VerifiedWeComText(_field(inner, "MsgId"), sender,
                                     _field(inner, "Content"), received_at, created)
        except KeyError as exc:
            raise WeComCallbackError("missing callback parameter") from None
        except (ValueError, OverflowError) as exc:
            if isinstance(exc, WeComCallbackError):
                raise
            raise WeComCallbackError("invalid callback message") from None

    def normalize(self, payload: object) -> ConversationMessage:
        if not isinstance(payload, VerifiedWeComText):
            raise WeComCallbackError("verified WeCom message required")
        return ConversationMessage(payload.message_id, self.channel, payload.sender_ref,
                                   payload.sender_ref, payload.text, payload.received_at)

    def authenticate(self, message: ConversationMessage) -> str:
        user_ref = self.config.sender_users.get(message.sender_ref)
        if message.channel != self.channel or message.conversation_ref != message.sender_ref or not user_ref:
            raise WeComCallbackError("unknown WeCom identity")
        return user_ref

    def send_reply(self, response: ConversationResponse) -> None:
        if response.conversation_ref not in self.config.sender_users:
            raise WeComCallbackError("unknown WeCom recipient")
        if response.status != "processing":
            self.outbound.send_text(response.conversation_ref, response.text)
