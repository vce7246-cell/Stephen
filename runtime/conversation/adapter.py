"""Channel identity boundary; future channels implement this protocol."""

from typing import Mapping, Protocol

from runtime.conversation.contracts import ConversationMessage, ConversationResponse


class ChannelAdapter(Protocol):
    channel: str

    def normalize(self, payload: object) -> ConversationMessage: ...

    def authenticate(self, message: ConversationMessage) -> str: ...

    def send_reply(self, response: ConversationResponse) -> None: ...


class LocalMockAdapter:
    """Local test adapter; sender_users stands in for verified channel identity."""

    def __init__(self, sender_users: Mapping[str, str], *, channel: str = "local"):
        if not sender_users or not channel:
            raise ValueError("mock channel requires sender bindings")
        self.channel = channel
        self.sender_users = dict(sender_users)
        self.sent_replies: list[ConversationResponse] = []

    def normalize(self, payload: object) -> ConversationMessage:
        if not isinstance(payload, dict) or set(payload) != {
                "message_id", "sender_ref", "conversation_ref", "text", "received_at"}:
            raise ValueError("invalid channel message")
        return ConversationMessage(channel=self.channel, **payload)

    def authenticate(self, message: ConversationMessage) -> str:
        user_ref = self.sender_users.get(message.sender_ref)
        if message.channel != self.channel or not user_ref:
            raise ValueError("unknown channel sender")
        return user_ref

    def send_reply(self, response: ConversationResponse) -> None:
        self.sent_replies.append(response)
