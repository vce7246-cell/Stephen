"""A TUI turn's model choice and interruptible CLIProxyAPI reply transport."""

from contextlib import suppress
from contextvars import ContextVar
import socket
from threading import Event

from runtime.cli.proxy_catalog import proxy_request
from stephen_tui.agent import AgentEvent


class ReplyTurn:
    def __init__(self, route: str | None, effort: str | None) -> None:
        self.route = route
        self.effort = effort
        self.usage: AgentEvent | None = None
        self.error: str | None = None
        self.proxy_started = False
        self._cancelled = Event()
        self._socket: socket.socket | None = None

    def _check_interrupt(self) -> None:
        if self._cancelled.is_set():
            raise ValueError("生成已中断")

    def _connected(self, connection: socket.socket) -> None:
        self._socket = connection
        self._check_interrupt()

    def interrupt(self) -> None:
        self._cancelled.set()
        connection = self._socket
        if connection is not None:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)

    def complete(self, endpoint: str, key: str, question: str, model: str) -> str:
        self.proxy_started = True
        payload = {"model": model, "messages": [{"role": "user", "content": question}]}
        if self.effort is not None:
            payload["reasoning_effort"] = self.effort
        try:
            self._check_interrupt()
            result = proxy_request(endpoint, key, payload=payload, timeout=120, on_connect=self._connected)
            self._check_interrupt()
            choices = result.get("choices")
            first = choices[0] if isinstance(choices, list) and choices else None
            message = first.get("message") if isinstance(first, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, str) or not content.strip():
                raise ValueError("CLIProxyAPI 未返回文本回复。")
        except ValueError as exc:
            self.error = "生成已中断" if self._cancelled.is_set() else str(exc)
            raise ValueError(self.error) from None
        finally:
            self._socket = None
        usage = result.get("usage")
        if isinstance(usage, dict):
            tokens = usage.get("prompt_tokens"), usage.get("completion_tokens")
            if all(type(value) is int and value >= 0 for value in tokens):
                self.usage = {"type": "usage", "inputTokens": tokens[0], "outputTokens": tokens[1]}
        return content


# asyncio.to_thread copies this value into the synchronous Harness worker.
current_reply_turn: ContextVar[ReplyTurn | None] = ContextVar("current_reply_turn", default=None)
