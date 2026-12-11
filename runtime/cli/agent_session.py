"""AgentSession adapter over Stephen's existing HarnessGateway."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal, InvalidOperation
from collections.abc import AsyncIterable, Callable
from typing import Any

from runtime.cli.proxy_reply import ReplyTurn, current_reply_turn
from runtime.harness.gateway import HarnessGateway
from stephen_tui.agent import AgentEvent, AgentSession, MockAgentSession, ReplyModels


class RealAgentSession(AgentSession):
    """Adapt the synchronous HarnessGateway task lifecycle to AgentSession."""

    def __init__(self, gateway: HarnessGateway, session_id: str, user_ref: str,
                 *, interrupt_hook: Callable[[], None] | None = None,
                 reply_models: ReplyModels | None = None) -> None:
        self.reply_models = reply_models
        self.gateway = gateway
        self.session_id = session_id
        self.user_ref = user_ref
        self.interrupt_hook = interrupt_hook
        self.interrupted = False
        self._pending_permissions: dict[str, asyncio.Future[str | None]] = {}
        self._always_allowed_tools: set[str] = set()
        self._active_interrupt: asyncio.Event | None = None
        self._active_turn: ReplyTurn | None = None

    async def send(self, msg: str) -> AsyncIterable[AgentEvent]:
        if self.interrupted:
            self.interrupted = False
            yield {"type": "error", "message": "生成已中断"}
            return
        route, effort = self.reply_models.selection if self.reply_models else (None, None)
        turn = ReplyTurn(route, effort)
        try:
            result = await self._run_interactive(msg, turn)
        except _SessionInterrupted:
            self.interrupted = False
            yield {"type": "error", "message": "生成已中断"}
            return
        # Approval decisions update this task's cumulative trace. An expired
        # approval can return a separate notice without a persisted task.
        task_id = result.task_id
        emitted = 0
        while True:
            trace = self._trace_events(task_id)
            for event in trace[emitted:]:
                yield event
            emitted = len(trace)
            if result.state != "waiting_input":
                for event in self._result_events(result, turn):
                    yield event
                return
            approval_id = self._approval_id(result.task_id)
            if not approval_id:
                return
            tool = self._approval_tool(result.task_id)
            decision = "allow"
            if tool not in self._always_allowed_tools:
                choice = asyncio.get_running_loop().create_future()
                self._pending_permissions[approval_id] = choice
                try:
                    yield {"type": "permission_request", "id": approval_id,
                           "tool": tool or "tool", "detail": result.text}
                    decision = await choice
                finally:
                    self._pending_permissions.pop(approval_id, None)
                if decision is None:
                    self.interrupted = False
                    yield {"type": "error", "message": "生成已中断"}
                    return
            mapped = "rejected" if decision == "deny" else "approved"
            result = await asyncio.to_thread(self.gateway.harness.decide_approval,
                                             self.session_id, self.user_ref, mapped, approval_id)
            if decision == "allow_always" and tool:
                self._always_allowed_tools.add(tool)

    def interrupt(self) -> None:
        self.interrupted = True
        if self._active_turn is not None:
            self._active_turn.interrupt()
        for choice in self._pending_permissions.values():
            if not choice.done():
                choice.set_result(None)
        if self._active_interrupt is not None:
            self._active_interrupt.set()
        if self.interrupt_hook is not None:
            self.interrupt_hook()

    def respond_permission(self, event_id: str, decision: str) -> None:
        if decision not in {"allow", "allow_always", "deny"}:
            raise ValueError("unsupported permission decision")
        choice = self._pending_permissions.get(event_id)
        if choice is not None and not choice.done():
            choice.set_result(decision)

    async def _run_interactive(self, msg: str, turn: ReplyTurn) -> Any:
        interrupt = asyncio.Event()
        self._active_interrupt = interrupt
        self._active_turn = turn
        token = current_reply_turn.set(turn)
        try:
            worker = asyncio.create_task(asyncio.to_thread(
                self.gateway.interactive, self.session_id, self.user_ref, msg))
        finally:
            current_reply_turn.reset(token)
        interrupted = asyncio.create_task(interrupt.wait())
        try:
            await asyncio.wait((worker, interrupted), return_when=asyncio.FIRST_COMPLETED)
            if interrupt.is_set():
                raise _SessionInterrupted
            return await worker
        finally:
            interrupted.cancel()
            if not worker.done():
                turn.interrupt()
                # The proxy socket can be shut down promptly. Let that worker
                # checkpoint the interrupted turn before the session is reused.
                if not turn.proxy_started:
                    worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            self._active_interrupt = None
            self._active_turn = None

    def _result_events(self, result: Any, turn: ReplyTurn) -> list[AgentEvent]:
        if turn.error and result.state != "completed":
            return [{"type": "error", "message": turn.error}]
        events: list[AgentEvent] = []
        usage = turn.usage or self._usage_event(result.task_id)
        if usage is not None:
            events.append(usage)
        deltas = getattr(result, "text_deltas", None)
        if deltas is not None and not isinstance(deltas, str):
            for text in deltas:
                if text:
                    events.append({"type": "text_delta", "text": text})
        elif result.text:
            events.append({"type": "text_delta", "text": result.text})
        if result.state == "completed":
            events.append({"type": "done"})
        else:
            events.append({"type": "error", "message": result.text})
        return events

    def _usage_event(self, task_id: str) -> AgentEvent | None:
        db = getattr(getattr(self.gateway.harness, "store", None), "db", None)
        if db is None:
            return None
        try:
            rows = db.execute(
                "SELECT normalized_usage, actual_cost FROM conversation_model_calls "
                "WHERE session_id=? AND task_id=? ORDER BY call_ordinal",
                (self.session_id, task_id)).fetchall()
        except (AttributeError, sqlite3.Error):
            return None
        if not rows:
            return None
        usages = []
        costs = []
        for row in rows:
            raw_usage = row["normalized_usage"] if isinstance(row, sqlite3.Row) else row[0]
            if not raw_usage:
                return None
            try:
                usage = json.loads(raw_usage) if isinstance(raw_usage, str) else raw_usage
            except (TypeError, ValueError):
                return None
            if not isinstance(usage, dict):
                return None
            input_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
            output_tokens = usage.get("completion_tokens", usage.get("output_tokens"))
            if (type(input_tokens) is not int or input_tokens < 0
                    or type(output_tokens) is not int or output_tokens < 0):
                return None
            usages.append((input_tokens, output_tokens))
            raw_cost = row["actual_cost"] if isinstance(row, sqlite3.Row) else row[1]
            if raw_cost is not None:
                try:
                    costs.append(Decimal(str(raw_cost)))
                except (InvalidOperation, ValueError):
                    return None
        cost: float | None = None
        if len(costs) == len(rows):
            cost = float(sum(costs))
        return {"type": "usage",
                "inputTokens": sum(item[0] for item in usages),
                "outputTokens": sum(item[1] for item in usages),
                "cost": cost}

    def _trace_events(self, task_id: str) -> list[AgentEvent]:
        trace = self.gateway.harness.trace(self.session_id, self.user_ref, task_id)
        events: list[AgentEvent] = []
        for item in trace:
            if item.event_type == "tool.started":
                events.append({"type": "tool_start", "id": item.call_id or item.tool_id or item.event_id,
                               "name": item.tool_id or "tool", "input": {}})
            elif item.event_type == "tool.completed":
                events.append({"type": "tool_end", "id": item.call_id or item.tool_id or item.event_id,
                               "ok": item.status == "success", "output": ""})
        return events

    def _approval_id(self, task_id: str) -> str | None:
        task = self.gateway.harness._task(task_id)
        return getattr(task, "approval_id", None) if task is not None else None

    def _approval_tool(self, task_id: str) -> str | None:
        trace = self.gateway.harness.trace(self.session_id, self.user_ref, task_id)
        requested = next((item for item in reversed(trace) if item.event_type == "approval.requested"), None)
        return requested.tool_id if requested else None


class _SessionInterrupted(Exception):
    pass


def create_agent_session(*, mock: bool, fixture: str | None = None, gateway: HarnessGateway | None = None,
                         session_id: str | None = None, user_ref: str | None = None,
                         reply_models: ReplyModels | None = None) -> AgentSession:
    if mock:
        if fixture is None:
            raise ValueError("mock AgentSession requires fixture")
        return MockAgentSession(fixture)
    if gateway is None or session_id is None or user_ref is None:
        raise ValueError("real AgentSession requires gateway, session_id and user_ref")
    return RealAgentSession(gateway, session_id, user_ref, reply_models=reply_models)

