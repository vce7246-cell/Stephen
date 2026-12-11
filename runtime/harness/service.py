"""Bounded LLM decisions over existing Skill -> Tool Adapter capability paths."""

import json
import re
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from runtime.approvals.service import ActionProposal, ApprovalStore, canonical_arguments
from runtime.ai_research.integration import AIResearchCapability
from runtime.calendar.integration import CalendarCapability
from runtime.gmail.integration import GmailCapability
from runtime.tasks.capability import TaskCapability
from runtime.tool_adapters.base import RuntimeToolOutcomeV1
from runtime.harness import bindings as tool_bindings
from runtime.harness.bindings import CapabilityInfo, ToolObservation
from runtime.harness.store import HarnessStore
from runtime.timing import stage


@dataclass(frozen=True)
class ConversationTurn:
    turn_id: str
    role: str
    text: str
    task_id: str
    private: bool = False


@dataclass(frozen=True)
class HarnessContext:
    current_user_message: str
    session_context: tuple[ConversationTurn, ...]
    capability_context: tuple[CapabilityInfo, ...]
    tool_results: tuple[ToolObservation, ...]
    task_state: str = "ready"
    omitted_session_turns: int = 0
    agent_decisions: bool = False
    project_context: dict | None = None


@dataclass(frozen=True)
class PlanCandidate:
    kind: str  # tool | finish | needs_input
    skill: str | None = None
    tool_id: str | None = None
    response: str | None = None
    reason: str | None = None


class StructuredPlanner(Protocol):
    def propose(self, context: HarnessContext) -> PlanCandidate: ...


@dataclass(frozen=True)
class TraceEvent:
    event_id: str
    sequence: int
    task_id: str
    event_type: str
    at_utc: str
    status: str | None = None
    skill: str | None = None
    tool_id: str | None = None
    call_id: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True)
class TaskResult:
    task_id: str
    state: str
    text: str
    transient: bool = False
    task_draft: dict | None = None
    execution_context: dict | None = None


@dataclass
class _Session:
    user_ref: str
    turns: list[ConversationTurn] = field(default_factory=list)


@dataclass
class _Task:
    session_id: str
    current_message: str = ""
    state: str = "ready"
    decisions: int = 0
    observations: list[ToolObservation] = field(default_factory=list)
    used_tools: set[str] = field(default_factory=set)
    tool_count: int = 0
    text: str = ""
    invocation_id: str | None = None
    workflow_run_id: str | None = None
    allowed_tools: tuple[str, ...] | None = None
    logical_day: str | None = None
    call_refs: list[str] = field(default_factory=list)
    observed_effects: list[str] = field(default_factory=list)
    provenance_refs: list[str] = field(default_factory=list)
    pending_status: str | None = None
    pending_review: bool = False
    approval_id: str | None = None
    recovered: bool = False
    context_notice: str | None = None
    decision: dict | None = None


class Harness:
    """The planner selects only; existing capabilities construct and execute ToolCalls."""

    def __init__(self, planner: StructuredPlanner, *, calendar: CalendarCapability | None = None,
                 gmail: GmailCapability | None = None,
                 ai_research: AIResearchCapability | None = None,
                 tasks: TaskCapability | None = None,
                 approval_actions: tuple = (), approval_store: ApprovalStore | None = None,
                 max_decisions: int = 6, max_tools: int = 2,
                 store: HarnessStore | None = None, model_only_user_ref: str | None = None,
                 model_only_allowed=None, agent_decisions=False, context_filter=None,
                 project_file_listing=None):
        if not callable(getattr(planner, "propose", None)):
            raise TypeError("structured planner required")
        if (type(max_decisions) is not int or type(max_tools) is not int
                or not 1 <= max_decisions <= 8 or not 1 <= max_tools <= max_decisions):
            raise ValueError("invalid bounded execution budget")
        self.planner, self.max_decisions, self.max_tools = planner, max_decisions, max_tools
        self.agent_decisions = agent_decisions
        self.context_filter = context_filter
        self.store = store
        if approval_actions and store is None:
            raise ValueError("effectful approvals require persistent Harness state")
        if approval_store is not None and (store is None or approval_store.db is not store.db):
            raise ValueError("approval store must use the Harness database")
        self.approval_store = approval_store or (ApprovalStore(store.db) if approval_actions else None)
        self._sessions: dict[str, _Session] = {}
        self._tasks: dict[str, _Task] = {}
        self._traces: dict[str, list[TraceEvent]] = {}
        self._bindings, self._approval_actions, owners = tool_bindings.register_tools(
            calendar, gmail, ai_research, tasks, project_file_listing=project_file_listing,
            agent_decisions=agent_decisions, model_only_user_ref=model_only_user_ref,
            approval_actions=approval_actions)
        if model_only_user_ref is not None:
            if (not tool_bindings.allows_model_only(self._bindings)
                    or not model_only_user_ref or not callable(model_only_allowed)):
                raise ValueError("model-only mode requires one user and no tools")
            owners.add(model_only_user_ref)
        if not owners or len(owners) != 1 or (not self._bindings and model_only_user_ref is None):
            raise ValueError("one user's registered Capabilities are required")
        self.model_only_allowed = model_only_allowed
        self._user_ref = owners.pop()

    def with_planner(self, planner: StructuredPlanner) -> "Harness":
        """Assembly keeps the live session snapshot and the existing stores and capabilities."""
        if not callable(getattr(planner, "propose", None)):
            raise TypeError("structured planner required")
        harness = copy(self)
        harness.planner = planner
        harness._sessions, harness._tasks, harness._traces = deepcopy(
            (self._sessions, self._tasks, self._traces))
        return harness

    def create_session(self, user_ref: str) -> str:
        if user_ref != self._user_ref:
            raise ValueError("authenticated user does not own these Capabilities")
        session_id = str(uuid4())
        if self.store:
            self.store.create_session(session_id, user_ref)
        self._sessions[session_id] = _Session(user_ref)
        return session_id

    def _session(self, session_id: str, user_ref: str) -> _Session:
        session = self._sessions.get(session_id)
        if session is None and self.store:
            row = self.store.session(session_id)
            if row is not None:
                session = self._sessions[session_id] = _Session(row["user_ref"])
        if session is None or session.user_ref != user_ref:
            raise ValueError("unknown session or user")
        return session

    def append_turn(self, session_id: str, user_ref: str, text: str,
                    *, task_id: str | None = None, invocation_id: str | None = None,
                    workflow_run_id: str | None = None,
                    allowed_tools: tuple[str, ...] | None = None,
                    logical_day: str | None = None) -> str:
        session = self._session(session_id, user_ref)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("nonempty user message required")
        if task_id is None:
            task_id = str(uuid4())
            self._tasks[task_id] = _Task(
                session_id, text, invocation_id=invocation_id,
                workflow_run_id=workflow_run_id, allowed_tools=allowed_tools,
                logical_day=logical_day)
            self._traces[task_id] = []
            self._emit(task_id, "task.created", "ready")
        else:
            if any(value is not None for value in (
                    invocation_id, workflow_run_id, allowed_tools, logical_day)):
                raise ValueError("workflow scope cannot change during continuation")
            task = self._task(task_id)
            if task is None or task.session_id != session_id or task.state != "waiting_input":
                raise ValueError("task is not waiting for input")
            task.state, task.current_message = "ready", text
            self._save(task_id)
        session.turns.append(ConversationTurn(str(uuid4()), "user", text, task_id))
        return task_id

    def turns(self, session_id: str, user_ref: str) -> tuple[ConversationTurn, ...]:
        return tuple(self._session(session_id, user_ref).turns)

    def restore_dialogue(self, session_id: str, user_ref: str) -> None:
        """Recover only completed, tool-free dialogue in an explicitly scoped session."""
        session = self._session(session_id, user_ref)
        if session.turns or self.store is None or not tool_bindings.allows_model_only(self._bindings):
            return
        rows = self.store.db.execute(
            "SELECT task_id,payload_json FROM harness_tasks WHERE session_id=? AND state='completed' "
            "ORDER BY updated_at DESC,rowid DESC LIMIT 4", (session_id,)).fetchall()
        for row in reversed(rows):
            data = json.loads(row['payload_json'])
            if data['used_tools'] or data['approval_id'] or data['workflow_run_id']:
                continue
            for role, text in (('user',data['current_message']),('assistant',data['text'])):
                session.turns.append(ConversationTurn(str(uuid4()),role,text,row['task_id']))

    def record_response(self, session_id: str, user_ref: str, text: str, response: str) -> None:
        """Record an already validated project response, without executing a plan."""
        if self._bindings or not isinstance(response,str) or not response.strip():
            raise ValueError('tool-free dialogue response required')
        task_id = self.append_turn(session_id,user_ref,text)
        self._finish(self._session(session_id,user_ref),task_id,'completed',response)

    def trace(self, session_id: str, user_ref: str, task_id: str) -> tuple[TraceEvent, ...]:
        self._session(session_id, user_ref)
        task = self._task(task_id)
        if task is None or task.session_id != session_id:
            raise ValueError("unknown task")
        return tuple(self._traces[task_id])

    def _task(self, task_id: str) -> _Task | None:
        task = self._tasks.get(task_id)
        if task is not None or not self.store:
            return task
        row = self.store.task(task_id)
        if row is None:
            return None
        data = json.loads(row["payload_json"])
        task = _Task(
            session_id=row["session_id"], current_message=data["current_message"],
            state=row["state"], decisions=data["decisions"],
            observations=[ToolObservation(**value) for value in data["observations"]],
            used_tools=set(data["used_tools"]), tool_count=data["tool_count"],
            text=data["text"], invocation_id=row["invocation_id"],
            workflow_run_id=data["workflow_run_id"],
            allowed_tools=tuple(data["allowed_tools"]) if data["allowed_tools"] else None,
            logical_day=data["logical_day"], call_refs=data["call_refs"],
            observed_effects=data["observed_effects"],
            provenance_refs=data["provenance_refs"],
            pending_status=data.get("pending_status"),
            pending_review=data.get("pending_review", False), recovered=True)
        task.approval_id = data.get("approval_id")
        task.context_notice = data.get("context_notice")
        task.decision = data.get('decision')
        self._tasks[task_id] = task
        self._traces[task_id] = [TraceEvent(**dict(value)) for value in self.store.trace(task_id)]
        return task

    def _payload(self, task: _Task) -> dict:
        payload = {"current_message": task.current_message, "decisions": task.decisions,
                "observations": [asdict(value) for value in task.observations],
                "used_tools": sorted(task.used_tools), "tool_count": task.tool_count,
                "text": task.text, "workflow_run_id": task.workflow_run_id,
                "allowed_tools": task.allowed_tools, "logical_day": task.logical_day,
                "call_refs": task.call_refs, "observed_effects": task.observed_effects,
                "provenance_refs": task.provenance_refs,
                "pending_status": task.pending_status,
                "pending_review": task.pending_review,
                "approval_id": task.approval_id,
                "context_notice": task.context_notice}
        if task.decision is not None:payload['decision'] = task.decision
        return payload

    def _save(self, task_id: str, events=()) -> None:
        if self.store:
            task = self._tasks[task_id]
            self.store.checkpoint(task_id, task.session_id, task.invocation_id,
                                  task.state, self._payload(task), events)

    def _emit(self, task_id: str, event_type: str, status: str | None = None,
              *, skill: str | None = None, tool_id: str | None = None,
              call_id: str | None = None, reason_code: str | None = None) -> None:
        self._emit_many(task_id, [(event_type, status, skill, tool_id, call_id, reason_code)])

    def _emit_many(self, task_id: str, entries: list[tuple]) -> None:
        trace = self._traces[task_id]
        events = [TraceEvent(str(uuid4()), len(trace) + index + 1, task_id,
                             event_type, datetime.now(timezone.utc).isoformat(),
                             status, skill, tool_id, call_id, reason)
                  for index, (event_type, status, skill, tool_id, call_id, reason)
                  in enumerate(entries)]
        self._save(task_id, events)
        trace.extend(events)

    def _context_notice(self, task_id: str) -> str | None:
        if not any(event.event_type == "context.compressed" for event in self._traces[task_id]):
            return None
        return self._tasks[task_id].context_notice or (
            "本次模型上下文曾压缩较早的会话、工具摘要或记忆；关键依据请重新核对。")

    def _record_model_route(self, task_id: str) -> None:
        route = getattr(self.planner, "route_decision", None)
        decision = route() if callable(route) else None
        notice = getattr(self.planner, "context_notice", None)
        current_notice = notice() if callable(notice) else None
        if current_notice:
            self._tasks[task_id].context_notice = current_notice
            self._emit(task_id, "context.compressed", "notice", reason_code="bounded_context")
        if decision is not None:
            provider, model, outcome, reason = decision
            self._emit(task_id, "model.route", outcome, skill=provider,
                       tool_id=model, reason_code=reason)

    def _context(self, session: _Session, task_id: str) -> HarnessContext:
        task = self._tasks[task_id]
        turns = []
        for turn in session.turns[-8:]:
            turn_task = self._task(turn.task_id)
            private = turn_task is not None and tool_bindings.contains_private_read(turn_task.used_tools)
            turns.append(ConversationTurn(turn.turn_id, turn.role, turn.text,
                                          turn.task_id, private))
        turns = tuple(turns)
        if not any(turn.task_id == task_id and turn.role == "user" for turn in turns):
            turns += (ConversationTurn(f"recovered:{task_id}", "user",
                                       task.current_message, task_id,
                                       tool_bindings.contains_private_read(task.used_tools)),)
        context = HarnessContext(task.current_message, turns,
                              tuple(info for info, _ in self._bindings.values()
                                    if task.allowed_tools is None or info.tool_id in task.allowed_tools),
                              tuple(self._tasks[task_id].observations), task.state,
                              max(0, len(session.turns) - 8),
                              bool(self.agent_decisions and task.workflow_run_id is None
                                   and task.allowed_tools is None))
        return self.context_filter(context) if self.context_filter and context.agent_decisions else context

    def decide_approval(self, session_id: str, user_ref: str,
                        decision: str, approval_id: str | None = None) -> TaskResult:
        session = self._session(session_id, user_ref)
        if self.approval_store is None or decision not in {"approved", "rejected"}:
            return TaskResult(str(uuid4()), "completed", "没有待确认操作。")
        pending = self.approval_store.pending(user_ref, session_id)
        if approval_id is not None:
            pending = [row for row in pending if row["approval_id"] == approval_id]
        if not pending:
            notice = ("确认已过期，请重新提出操作。" if self.approval_store.had_expired(
                user_ref, session_id) else "没有待确认操作。")
            return TaskResult(str(uuid4()), "completed", notice)
        if len(pending) != 1:
            choices = "\n".join(f"{row['approval_id']}：{row['summary']}" for row in pending[:5])
            return TaskResult(str(uuid4()), "waiting_input",
                              "有多项待确认操作，请回复“确认 <编号>”或“取消 <编号>”：\n" + choices)
        row = pending[0]
        task_id = row["task_id"]
        task = self._task(task_id)
        if (task is None or task.session_id != session_id
                or task.approval_id != row["approval_id"]
                or task.state != "waiting_input"):
            return TaskResult(task_id, "blocked", "待确认任务状态不一致；未执行操作。")
        if not self.approval_store.decide(row["approval_id"], decision):
            return TaskResult(task_id, "blocked", "确认已失效；未执行操作。")
        if decision == "rejected":
            return self._finish(session, task_id, "completed", "已取消：" + row["summary"],
                                "approval_rejected")
        action = self._approval_actions.get(row["action_name"])
        try:
            stored_args = json.loads(row["arguments_json"])
            _, digest = canonical_arguments(row["action_name"], stored_args)
            proposal = action.propose(task.current_message) if action else None
            _, current_digest = canonical_arguments(proposal.action_name, proposal.arguments)
            invocation = action.build_invocation(proposal, row["approval_id"])
            call = invocation.tool_call
            _, call_digest = canonical_arguments(call.tool_id, call.arguments)
            descriptor = action.executor.registry.resolve(
                action.tool_id, action.capability, action.tool_version).descriptor
            valid = (digest == row["arguments_hash"] == current_digest == call_digest
                     and proposal.summary == row["summary"]
                     and action.user_ref == user_ref and action.authorized(proposal)
                     and call.call_id == row["approval_id"]
                     and invocation.idempotency_key == row["approval_id"]
                     and set(call.expected_effects) == set(descriptor.effects))
        except Exception:
            valid = False
        if not self.approval_store.start_execution(row["approval_id"]):
            return TaskResult(task_id, "blocked", "该确认已处理；未再次执行。")
        task.state = "tool_inflight"
        self._emit(task_id, "approval.executing", "running",
                   skill=action.skill if action else None, tool_id=row["action_name"])
        if not valid:
            self.approval_store.finish_execution(row["approval_id"], "denied")
            return self._finish(session, task_id, "blocked", "操作参数或权限已变化；未执行。",
                                "approval_binding_invalid")
        try:
            outcome = action.executor.invoke(
                invocation, capability=action.capability,
                tool_version=action.tool_version)
            if not isinstance(outcome, RuntimeToolOutcomeV1):
                raise TypeError("invalid action outcome")
            result = outcome.result
            if (result.call_id != row["approval_id"] or result.tool_id != row["action_name"]):
                raise ValueError("action result identity mismatch")
        except Exception:
            self.approval_store.finish_execution(row["approval_id"], "unknown")
            return self._finish(session, task_id, "blocked", "执行结果未确认，需要人工检查。",
                                "unknown_effect")
        transient_text = tool_bindings.private_approval_text(row["action_name"], outcome)
        if transient_text is not None:
            self.approval_store.finish_execution(row["approval_id"], "completed")
            return self._finish_transient(session, task_id, transient_text)
        if result.status == "success" and outcome.effect_certainty == "observed":
            followup = tool_bindings.approval_followup(row["action_name"], action, proposal)
            self.approval_store.finish_execution(row["approval_id"], "completed")
            state, text, reason = tool_bindings.observed_approval_reply(row["summary"], followup)
            return self._finish(session, task_id, state, text, reason)
        state = "unknown" if outcome.effect_certainty == "unknown" else "denied"
        self.approval_store.finish_execution(row["approval_id"], state)
        return self._finish(session, task_id, "blocked",
                            "执行结果未确认，需要人工检查。" if state == "unknown"
                            else tool_bindings.denied_approval_text(row["action_name"]),
                            "unknown_effect" if state == "unknown" else "tool_unavailable")

    def _finish(self, session: _Session, task_id: str, state: str,
                text: str, reason: str | None = None) -> TaskResult:
        task = self._tasks[task_id]
        if task.decision and task.decision['decision'] == 'tool':
            label = '使用已有授权工具' if state == 'completed' else '工具请求未完成'
            text = '处理方式：'+label+'。'+task.decision['reason']+'\n'+text
        notice = self._context_notice(task_id)
        if notice:
            text += "\n" + notice
        task.state, task.text = state, text
        session.turns.append(ConversationTurn(str(uuid4()), "assistant", text, task_id))
        self._emit(task_id, "task.finished", state, reason_code=reason)
        return TaskResult(task_id, state, text, execution_context=task.decision)

    def _finish_transient(self, session: _Session, task_id: str, text: str) -> TaskResult:
        placeholder = tool_bindings.PRIVATE_READ_PLACEHOLDER
        self._finish(session, task_id, "completed", placeholder, "private_read_completed")
        return TaskResult(task_id, "completed", text, True)

    def _can_respond_directly(self, task: _Task) -> bool:
        from runtime.conversation.intent_routing import discussion_request
        if task.current_message.startswith("用独立模型规划："):
            return False
        if (task.workflow_run_id or task.allowed_tools is not None or task.observations
                or not callable(getattr(self.planner, "respond", None))):
            return False
        message = task.current_message.removeprefix("用独立模型回答：").casefold()
        if discussion_request(message):
            return True
        if any(binding.matches(message) for binding in self._bindings.values()):
            return False
        return self.ordinary_response_allowed(message)

    @staticmethod
    def ordinary_response_allowed(message: str) -> bool:
        from runtime.conversation.intent_routing import discussion_request
        # Ambiguous or tool-oriented requests stay with the validated planner/tool path.
        if discussion_request(message):
            return True
        return re.search(
            r"最新|实时|查|搜索|邮件|日历|日程|安排|提醒|发送|读取|联网|"
            r"新闻|更新|天气|股价|汇率|账号|账户|附件|文件|收件箱|帮我订|"
            r"\b(?:latest|search|look up|email|gmail|"
            r"calendar|schedule|send|weather|news|stock|price|file|browse|"
            r"inbox|meeting|availability)\b",
            message.casefold()) is None

    def continue_task(self, session_id: str, user_ref: str, task_id: str, *,
                      plan_only: bool = False) -> TaskResult:
        session = self._session(session_id, user_ref)
        task = self._task(task_id)
        if task is None or task.session_id != session_id or task.state not in {"ready", "running", "tool_inflight"}:
            raise ValueError("task is not ready")
        if task.state == "tool_inflight":
            return self._finish(session, task_id, "blocked", "执行效果未确认，需要人工检查。",
                                "unknown_effect")
        if task.pending_status is not None:
            if task.pending_review:
                return self._finish(session, task_id, "blocked", "执行效果未确认，需要人工检查。",
                                    "unknown_effect")
            if task.pending_status in {"authorization_required", "denied", "error"}:
                return self._finish(session, task_id, "blocked", task.observations[-1].text,
                                    "tool_unavailable")
            task.pending_status = None
        task.state = "running"
        self._save(task_id)
        if self.model_only_allowed is not None:
            if not self.model_only_allowed(task.current_message):
                return self._finish(session, task_id, "blocked",
                                    "当前问题没有有效的首选普通问答授权或超出允许范围。",
                                    "authorization_required")
            if not self._can_respond_directly(task) and not self._context(session, task_id).agent_decisions:
                return self._finish(session, task_id, "blocked",
                                    "此入口仅允许普通问答；工具或实时请求需要相应能力授权。",
                                    "capability_unavailable")
        if (not plan_only and self._can_respond_directly(task)
                and not self._context(session, task_id).agent_decisions):
            try:
                response = self.planner.respond(self._context(session, task_id))
                task.decisions += 1
                self._record_model_route(task_id)
                self._emit(task_id, "response.direct", "completed")
                return self._finish(session, task_id, "completed", response)
            except Exception:
                self._record_model_route(task_id)
                return self._finish(session, task_id, "blocked", "暂时无法回复此消息。",
                                    "model_unavailable")
        while task.decisions < self.max_decisions:
            # Observe/context is in-memory and intentionally absent from the trace payload.
            context = self._context(session, task_id)
            task.decisions += 1
            try:
                with stage(f"planner_round_{task.decisions}"):
                    candidate = self.planner.propose(context)
            except Exception as exc:
                self._record_model_route(task_id)
                from runtime.harness.planner import PlanValidationError
                if isinstance(exc, PlanValidationError):
                    if str(exc) == "independent planning authorization unavailable":
                        return self._finish(session, task_id, "blocked",
                                            "独立规划未执行：授权或当前数据范围不允许。请核对模型路径，或改用本地规划。",
                                            "invalid_plan")
                    return self._finish(session, task_id, "blocked", "无法验证下一步计划。",
                                        "invalid_plan")
                return self._finish(session, task_id, "blocked", "暂时无法规划此任务。",
                                    "planner_unavailable")
            self._record_model_route(task_id)
            if context.agent_decisions and not task.observations and isinstance(candidate, PlanCandidate):
                task.decision = dict(kind='agent_decision',decision=candidate.kind,
                                     reason=candidate.reason or '需要进一步核对完成方式')
                self._save(task_id)
            if plan_only and (not isinstance(candidate, PlanCandidate) or candidate.kind != 'codex'):
                return self._finish(session, task_id, 'blocked',
                                    '计划预览未获 CODEX 选路，已停止；未生成正文或审批。',
                                    'plan_preview_route_required')
            if (context.agent_decisions and not task.observations
                    and isinstance(candidate, PlanCandidate)
                    and candidate.kind in {'direct', 'codex', 'blocked', 'needs_input'}):
                reason = candidate.reason or '需要进一步核对完成方式'
                metadata = dict(kind='agent_decision', decision=candidate.kind, reason=reason)
                if candidate.kind == 'direct':
                    try:
                        response_context=self._context(session,task_id)
                        response=self.planner.respond(response_context)
                        current_context=self._context(session,task_id)
                        if response_context.session_context and not current_context.session_context:
                            raise PermissionError('conversation authorization changed during response')
                        text = '处理方式：我直接完成。'+reason+'\n'+response
                        result = self._finish(session, task_id, 'completed', text)
                    except Exception:
                        result = self._finish(session, task_id, 'blocked', '暂时无法回复此消息。')
                else:
                    state = 'blocked' if candidate.kind == 'blocked' else 'waiting_input'
                    result = self._finish(session, task_id, state,
                                          candidate.response or reason)
                return TaskResult(result.task_id, result.state, result.text,
                                  execution_context=metadata)
            if task.allowed_tools is None and not task.observations:
                candidate = tool_bindings.private_tool_candidate(
                    self._bindings, context.current_user_message, candidate, PlanCandidate)
            if (not isinstance(candidate, PlanCandidate) or type(candidate.kind) is not str
                    or candidate.kind not in {"tool", "finish", "needs_input"}):
                return self._finish(session, task_id, "blocked", "无法验证下一步计划。",
                                    "invalid_plan")
            bound = (self._bindings.get(candidate.tool_id)
                     if isinstance(candidate.tool_id, str) else None)
            proposed = (bound.info if candidate.kind == "tool" and bound
                        and candidate.skill == bound.info.skill else None)
            self._emit(task_id, "plan.proposed", candidate.kind,
                       skill=proposed.skill if proposed else None,
                       tool_id=proposed.tool_id if proposed else None)
            if candidate.kind == "needs_input":
                if not isinstance(candidate.response, str) or not candidate.response.strip():
                    return self._finish(session, task_id, "blocked", "无法验证所需信息。",
                                        "invalid_question")
                task.state = "waiting_input"
                session.turns.append(ConversationTurn(str(uuid4()), "assistant",
                                                      candidate.response, task_id))
                return TaskResult(task_id, task.state, candidate.response)
            if candidate.kind == "finish":
                if not task.observations:
                    return self._finish(session, task_id, "blocked", "没有已验证的工具结果。",
                                        "no_evidence")
                # A model cannot replace normalized results with unsupported claims.
                with stage("final_synthesis"):
                    text = "\n".join(observation.text for observation in task.observations)
                return self._finish(session, task_id, "completed", text)
            if (bound is None or candidate.skill != bound.info.skill
                    or not bound.matches(context.current_user_message)
                    or (task.allowed_tools is not None
                        and any(tool_id not in task.allowed_tools for tool_id in bound.tool_ids))
                    or candidate.tool_id in task.used_tools
                    or task.tool_count + len(bound.tool_ids) > self.max_tools):
                return self._finish(session, task_id, "blocked", "该工具未获准用于当前请求。",
                                    "unapproved_tool")
            info, capability = bound
            # Recheck the current scoped authorization after Planner returns.
            context = self._context(session, task_id)
            if info.tool_id in self._approval_actions:
                try:
                    proposal = capability.propose(context.current_user_message)
                    if (not isinstance(proposal, ActionProposal)
                            or proposal.action_name != info.tool_id
                            or not capability.authorized(proposal)):
                        raise PermissionError("unapproved effectful action")
                    preview_id = str(uuid4())
                    preview = capability.build_invocation(proposal, preview_id)
                    descriptor = capability.executor.registry.resolve(
                        info.tool_id, capability.capability,
                        capability.tool_version).descriptor
                    _, proposed_digest = canonical_arguments(
                        proposal.action_name, proposal.arguments)
                    _, preview_digest = canonical_arguments(
                        preview.tool_call.tool_id, preview.tool_call.arguments)
                    grant = capability.executor.grant_checker.check(preview, descriptor)
                    if (preview_digest != proposed_digest
                            or preview.tool_call.call_id != preview_id
                            or set(preview.tool_call.expected_effects) != set(descriptor.effects)
                            or not grant.allowed or grant.binding_id != descriptor.binding_id):
                        raise PermissionError("effectful action Grant or arguments changed")
                    approval = self.approval_store.create(
                        session.user_ref, session_id, task_id, proposal)
                except Exception as exc:
                    if tool_bindings.preview_needs_input(exc):
                        task.state = "waiting_input"
                        session.turns.append(ConversationTurn(str(uuid4()), "assistant",
                                                              str(exc), task_id))
                        return TaskResult(task_id, "waiting_input", str(exc))
                    return self._finish(session, task_id, "blocked", "该操作未获准执行。",
                                        "tool_unavailable")
                task.approval_id = approval["approval_id"]
                task.state = "waiting_input"
                self._emit(task_id, "approval.requested", "waiting_input",
                           skill=info.skill, tool_id=info.tool_id)
                text = (f"请确认：{proposal.summary}\n编号：{approval['approval_id']}。"
                        "回复“确认”执行，或回复“取消”放弃。"
                        f"有效期至 {approval['expires_at']}。")
                session.turns.append(ConversationTurn(str(uuid4()), "assistant", text, task_id))
                return TaskResult(task_id, "waiting_input", text)
            task.used_tools.add(info.tool_id)
            task.tool_count += len(bound.tool_ids)
            task.state = "tool_inflight"
            self._emit(task_id, "tool.started", "running", skill=info.skill, tool_id=info.tool_id)
            try:
                kwargs = bound.call_arguments(task.workflow_run_id, task.invocation_id, task.logical_day)
                from runtime.goals.execution import current_execution
                execution = current_execution()
                if (execution and execution[1] is not None
                        and not execution[0].owns(execution[1]["run_id"], execution[2], execution[3]())):
                    return self._finish(session, task_id, "blocked", "Goal 复查占用已失效，请人工核对原执行。", "goal_lease_invalid")
                with stage("tool_execution"):
                    reply = bound.invoke(context, kwargs)
                if bound.needs_input(reply):
                    task.state = "waiting_input"
                    self._emit(task_id, "tool.completed", "needs_input", skill=info.skill,
                               tool_id=info.tool_id)
                    session.turns.append(ConversationTurn(str(uuid4()), "assistant",
                                                          reply.text, task_id))
                    return TaskResult(task_id, "waiting_input", reply.text)
                outcomes = bound.outcomes(reply)
                observation = bound.observation(reply, outcomes)
            except Exception:
                return self._finish(session, task_id, "blocked", "工具执行失败，结果未确认。",
                                    "unknown_effect")
            task.observations.append(observation)
            task.state = "running"
            task.pending_status = reply.status
            task.pending_review = any(o.effect_certainty == "unknown" or
                                      (o.retry_disposition == "requires_review" and
                                       o.result.status != "partial") for o in outcomes)
            task.call_refs.extend(o.result.call_id for o in outcomes)
            task.observed_effects.extend(effect for o in outcomes for effect in o.result.observed_effects)
            task.provenance_refs.extend(ref for o in outcomes for ref in o.result.provenance)
            self._emit_many(task_id, [("tool.completed", o.result.status, info.skill,
                                       bound.tool_ids[index],
                                       o.result.call_id, None)
                                      for index, o in enumerate(outcomes)] or
                            [("tool.completed", reply.status, info.skill, info.tool_id, None, None)])
            # Evaluate actual outcome; no automatic retry or alternate provider.
            if task.pending_review:
                return self._finish(session, task_id, "blocked", "执行效果未确认，需要人工检查。",
                                    "unknown_effect")
            if reply.status in {"authorization_required", "denied", "error"}:
                return self._finish(session, task_id, "blocked", reply.text, "tool_unavailable")
            task.pending_status = None
            resolved = bound.resolved_reply(
                reply, outcomes, message=task.current_message, observations=task.observations,
                single_interactive_call=(len(self._bindings) == 1 and task.workflow_run_id is None
                                         and task.allowed_tools is None and task.decisions == 1))
            if resolved is not None:
                text, reason = resolved
                return self._finish(session, task_id, "completed", text, reason)
        if task.observations:
            return self._finish(session, task_id, "completed",
                                "已达到执行上限；" + "\n".join(
                                    observation.text for observation in task.observations),
                                "decision_limit")
        return self._finish(session, task_id, "blocked", "已达到任务执行上限。",
                            "decision_limit")
