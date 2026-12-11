"""Provider-independent conversation boundary contracts."""

from dataclasses import dataclass
from datetime import datetime


def _ref(value: str, name: str, limit: int = 256) -> None:
    if (type(value) is not str or not value or value != value.strip()
            or len(value) > limit or any(ord(char) < 32 for char in value)):
        raise ValueError(f"invalid {name}")


@dataclass(frozen=True)
class ConversationMessage:
    message_id: str
    channel: str
    sender_ref: str
    conversation_ref: str
    text: str
    received_at: str

    def __post_init__(self):
        for name, limit in (("message_id", 128), ("channel", 64),
                            ("sender_ref", 256), ("conversation_ref", 256)):
            _ref(getattr(self, name), name, limit)
        if type(self.text) is not str or not self.text.strip() or len(self.text) > 16000:
            raise ValueError("invalid message text")
        if type(self.received_at) is not str:
            raise ValueError("invalid received_at")
        try:
            stamp = datetime.fromisoformat(self.received_at)
        except ValueError as exc:
            raise ValueError("invalid received_at") from exc
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("received_at must include timezone")


@dataclass(frozen=True)
class ConversationResponse:
    conversation_ref: str
    text: str
    status: str
    task_ref: str | None
    trace_ref: str | None
    task_draft: dict | None = None
    execution_context: dict | None = None

    def __post_init__(self):
        _ref(self.conversation_ref, "conversation_ref")
        if type(self.text) is not str or len(self.text) > 50000:
            raise ValueError("invalid response text")
        if self.status not in {"completed", "waiting_input", "blocked", "error", "processing"}:
            raise ValueError("invalid response status")
        if self.task_ref is not None:
            _ref(self.task_ref, "task_ref")
        if self.trace_ref is not None:
            _ref(self.trace_ref, "trace_ref")
        if self.status in {"error", "processing"} and (self.task_ref or self.trace_ref):
            raise ValueError("unavailable response cannot expose task references")


@dataclass(frozen=True)
class ConversationSession:
    channel: str
    conversation_ref: str
    sender_ref: str
    user_ref: str
    harness_session_ref: str
    created_at: str

    def __post_init__(self):
        for name in ("channel", "conversation_ref", "sender_ref", "user_ref",
                     "harness_session_ref"):
            _ref(getattr(self, name), name)
