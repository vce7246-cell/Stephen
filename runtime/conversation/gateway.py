"""External conversation messages to the existing Agent Gateway only."""

import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from typing import Protocol

from runtime.conversation.adapter import ChannelAdapter
from runtime.conversation.contracts import ConversationResponse
from runtime.conversation.store import ConversationStore
from runtime.harness.service import TaskResult
from runtime.timing import stage


_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClaimedTurn:
    channel: str
    sender_ref: str
    conversation_ref: str
    message_id: str
    user_ref: str
    session_id: str
    turn_id: str


current_turn = ContextVar("claimed_conversation_turn", default=None)


def conversation_turn_id(channel, sender, message_id):
    return str(uuid5(NAMESPACE_URL, 'conversation-turn:' + json.dumps([channel, sender, message_id])))


def decision_session(session, user, project):
    return str(uuid5(NAMESPACE_URL, 'agent-decision:'+json.dumps([session,user,project])))


class AgentGateway(Protocol):
    def create_session(self, user_ref: str) -> str: ...

    def interactive(self, session_id: str, user_ref: str, text: str) -> TaskResult: ...


class ConversationGateway:
    _BOT_CHANNELS = frozenset({"wecom", "whatsapp"})

    def __init__(self, agent: AgentGateway, store: ConversationStore,
                 adapters: tuple[ChannelAdapter, ...]):
        if (not callable(getattr(agent, "create_session", None))
                or not callable(getattr(agent, "interactive", None))):
            raise TypeError("Agent Gateway required")
        if not adapters or len({item.channel for item in adapters}) != len(adapters):
            raise ValueError("unique channel adapters required")
        self.agent = agent
        self.store = store
        self.adapters = {item.channel: item for item in adapters}

    def receive(self, channel: str, payload: object) -> ConversationResponse:
        with stage("conversation_gateway"):
            return self._receive(channel, payload)

    def _receive(self, channel: str, payload: object) -> ConversationResponse:
        adapter = self.adapters.get(channel)
        if adapter is None:
            raise ValueError("unregistered channel")
        message = adapter.normalize(payload)
        if message.channel != channel:
            raise ValueError("channel mismatch")
        user_ref = adapter.authenticate(message)
        session, cached, duplicate = self.store.claim(
            message, user_ref, self.agent.create_session)
        if duplicate:
            return cached or ConversationResponse(
                message.conversation_ref, "消息正在处理。", "processing", None, None)
        try:
            turn = ClaimedTurn(channel, message.sender_ref, message.conversation_ref,
                               message.message_id, user_ref, session.harness_session_ref,
                               conversation_turn_id(channel, message.sender_ref, message.message_id))
            token = current_turn.set(turn)
            try:
                result = self.agent.interactive(session.harness_session_ref, user_ref, message.text)
            finally:
                current_turn.reset(token)
            if not isinstance(result, TaskResult) or result.state not in {
                    "completed", "waiting_input", "blocked"}:
                raise ValueError("invalid Agent Gateway result")
            transient = result.transient
            bot_channel = channel in self._BOT_CHANNELS
            response = ConversationResponse(
                message.conversation_ref, result.text, result.state,
                None if bot_channel else result.task_id,
                None if bot_channel else f"harness-trace:{result.task_id}",
                task_draft=result.task_draft, execution_context=result.execution_context)
        except Exception as exc:
            _logger.error("agent interaction failed: %s", type(exc).__name__)
            transient = False
            response = ConversationResponse(
                message.conversation_ref, "暂时无法处理此消息。", "error", None, None)
        self.store.complete(message, response, transient=transient)
        return response
