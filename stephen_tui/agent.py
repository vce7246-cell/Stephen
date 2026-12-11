"""AgentSession contracts and the fixture-backed mock implementation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterable
from pathlib import Path
from dataclasses import dataclass
from typing import Any, TypedDict
from .excerpt import HistoryExcerpt


class AgentEvent(TypedDict, total=False):
    type: str
    text: str
    id: str
    name: str
    input: Any
    ok: bool
    output: str
    tool: str
    detail: str
    inputTokens: int
    outputTokens: int
    contextPercent: float
    cost: float | None
    model: str
    message: str


class ReplyModels:
    """Reply route selection local to one session; recheck availability on selection."""

    def __init__(self, current: str, available: Callable[[], tuple[str, ...]], *,
                 efforts: Callable[[str], tuple[str, ...]] | None = None) -> None:
        self._selection: tuple[str, str | None] = (current, None)
        self.available = available
        self.efforts = efforts or (lambda _route: ())

    @property
    def current(self) -> str:
        return self._selection[0]

    @property
    def effort(self) -> str | None:
        return self._selection[1]

    @property
    def selection(self) -> tuple[str, str | None]:
        return self._selection

    def select(self, route: str, effort: str | None = None) -> None:
        if route not in self.available():
            raise ValueError("所选回复路由已不可用。")
        if effort is not None and effort not in self.efforts(route):
            raise ValueError("所选模型不支持该思考强度。")
        self._selection = (route, effort)


@dataclass(frozen=True)
class SessionHistory:
    primary: str
    sessions: Callable[[], dict[str, str]]
    restore: Callable[[str, bool], tuple[AgentSession, tuple[tuple[str, str], ...]]]


class AgentSession:
    """Protocol-shaped base class consumed by the TUI layer."""

    reply_models: ReplyModels | None = None
    history: SessionHistory | None = None
    compact: Callable[[str], tuple[int, int]] | None = None
    task_notifications: Callable[[], AsyncIterator[str]] | None = None

    model_label: str | None = None

    def send(self, msg: str) -> AsyncIterable[AgentEvent]:
        raise NotImplementedError

    def interrupt(self) -> None:
        raise NotImplementedError

    def respond_permission(self, event_id: str, decision: str) -> None:
        raise NotImplementedError


_EVENT_TYPES = {
    "text_delta",
    "tool_start",
    "tool_end",
    "permission_request",
    "model_changed",
    "usage",
    "usage_unknown",
    "done",
    "error",
}
_PERMISSION_DECISIONS = {"allow", "allow_always", "deny"}


class MockAgentSession(AgentSession):
    """Replay events from a JSON fixture with an optional per-event delay."""

    def __init__(self, fixture: str | Path | Iterable[AgentEvent], delay: float = 0.0) -> None:
        if delay < 0:
            raise ValueError("delay must be non-negative")
        self.delay = delay
        self.interrupted = False
        self.permission_responses: dict[str, str] = {}
        self._events = self._load_events(fixture)

    def _load_events(self, fixture: str | Path | Iterable[AgentEvent]) -> list[AgentEvent]:
        if isinstance(fixture, (str, Path)):
            data = json.loads(Path(fixture).read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("replyModels"):
                values = data["replyModels"]
                if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
                    raise ValueError("fixture replyModels must be a list of non-empty route names")
                routes = tuple(values)
                levels = data.get("reasoningEfforts", {})
                if not isinstance(levels, dict) or any(
                    route not in routes or not isinstance(options, list)
                    or not all(isinstance(value, str) and value.strip() for value in options)
                    for route, options in levels.items()
                ):
                    raise ValueError("fixture reasoningEfforts must map reply models to lists of effort levels")
                self.reply_models = ReplyModels(routes[0], lambda: routes,
                                                efforts=lambda route: tuple(levels.get(route, ())))
            if isinstance(data, dict) and "history" in data:
                records = data["history"]
                primary = self.reply_models.current if self.reply_models else "default-model"

                def attach(session, current):
                    excerpt = HistoryExcerpt()

                    def compact(keyword):
                        if (not getattr(session, "history_shared", False)
                                or session.reply_models and session.reply_models.current != primary):
                            raise ValueError("当前主回复路由没有本会话的历史授权。")
                        turns = records[current][-8:]
                        return excerpt.select([(str(i), t["text"]) for i, t in enumerate(turns)], keyword)

                    session.compact = compact
                    def restore(key, share):
                        if key not in records or key == current:
                            raise ValueError("历史会话不可用。")
                        target = MockAgentSession(fixture, self.delay)
                        target.history_shared = share
                        attach(target, key)
                        session.history_shared = False
                        return target, tuple((t["role"], t["text"]) for t in records[key])
                    session.history = SessionHistory(primary, lambda: {k: k for k in records if k != current}, restore)

                attach(self, None)
            events = data["events"] if isinstance(data, dict) else data
        else:
            events = list(fixture)
        if not isinstance(events, list):
            raise ValueError("fixture events must be a list")
        result: list[AgentEvent] = []
        for event in events:
            if not isinstance(event, dict) or event.get("type") not in _EVENT_TYPES:
                raise ValueError("fixture contains an unsupported AgentEvent")
            result.append(dict(event))
        return result

    async def _replay(self) -> AsyncIterable[AgentEvent]:
        self.interrupted = False
        for event in self._events:
            if self.interrupted:
                return
            if self.delay:
                await asyncio.sleep(self.delay)
            yield dict(event)

    def send(self, msg: str) -> AsyncIterable[AgentEvent]:
        if not isinstance(msg, str):
            raise TypeError("message must be a string")
        return self._replay()

    def interrupt(self) -> None:
        self.interrupted = True

    def respond_permission(self, event_id: str, decision: str) -> None:
        if decision not in _PERMISSION_DECISIONS:
            raise ValueError("unsupported permission decision")
        self.permission_responses[event_id] = decision

