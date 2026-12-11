"""One Harness entry point for interactive and reviewed scheduled work."""

import re
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from runtime.core.contracts_v1 import (AgentInvocationV1, AgentOutcomeV1,
                                       NotificationProposalV1, VERSION)
from runtime.harness.service import Harness, TaskResult
from runtime.database.repositories import Repository
from runtime.workflows.definitions import (AI_RESEARCH_BRIEFING_ID,
                                           AI_RESEARCH_BRIEFING_VERSION,
                                           CALENDAR_BRIEFING_ID,
                                           CALENDAR_BRIEFING_VERSION,
                                           GOAL_REVIEW_ID, GOAL_REVIEW_VERSION)


class HarnessGateway:
    def __init__(self, harness: Harness, clock=lambda: datetime.now(timezone.utc)):
        if harness.store is None:
            raise ValueError("scheduled invocation requires persistent Harness state")
        self.harness = harness
        self.clock = clock

    def create_session(self, user_ref: str) -> str:
        return self.harness.create_session(user_ref)

    def interactive(self, session_id: str, user_ref: str, text: str, *,
                    plan_only: bool = False) -> TaskResult:
        if plan_only:
            task_id = self.harness.append_turn(session_id, user_ref, text)
            return self.harness.continue_task(session_id, user_ref, task_id, plan_only=True)
        if self.harness.approval_store is not None:
            decision = re.fullmatch(
                r"(确认|同意|执行|取消|不执行)(?:\s+([0-9a-fA-F-]{36}))?",
                text.strip())
            if decision:
                return self.harness.decide_approval(
                    session_id, user_ref,
                    "rejected" if decision[1] in {"取消", "不执行"} else "approved",
                    decision[2])
        selection = re.fullmatch(r"第([1-3])封", text.strip())
        if selection:
            turns = self.harness.turns(session_id, user_ref)
            if (len(turns) >= 2 and turns[-1].role == "assistant"
                    and "封候选邮件，请选一封：" in turns[-1].text
                    and turns[-2].role == "user"
                    and turns[-1].task_id == turns[-2].task_id
                    and self.harness._task(turns[-1].task_id) is not None
                    and self.harness._task(turns[-1].task_id).state == "waiting_input"):
                original = re.fullmatch(
                    r"(?:读取|读|查看)(.+?)的邮件(?:正文|附件内容|内容)[？?。！!]?",
                    turns[-2].text.strip())
                if original and ({"gmail.body", "gmail.attachment"}
                                 & self.harness._approval_actions.keys()):
                    if "gmail.attachment" in self.harness._approval_actions and (
                            "附件" in turns[-2].text and "内容" in turns[-2].text):
                        text = f"读取{original[1]}第{selection[1]}封的邮件附件内容"
                    else:
                        text = f"读取{original[1]}第{selection[1]}封的邮件正文"
            if text.strip() == selection[0]:
                return TaskResult(str(uuid4()), "waiting_input",
                                  "候选列表已不可用；请重新说明日期、发件人或主题线索。")
        attachment_selection = re.fullmatch(r"第([1-3])个附件", text.strip())
        if attachment_selection:
            turns = self.harness.turns(session_id, user_ref)
            if (len(turns) >= 2 and turns[-1].role == "assistant"
                    and "个附件，请选一个：" in turns[-1].text
                    and turns[-2].role == "user" and turns[-1].task_id == turns[-2].task_id
                    and self.harness._task(turns[-1].task_id) is not None
                    and self.harness._task(turns[-1].task_id).state == "waiting_input"):
                original = re.fullmatch(
                    r"(?:读取|读|查看)(.+?)的邮件(?:中的)?附件内容[？?。！!]?",
                    turns[-2].text.strip())
                if original and "gmail.attachment" in self.harness._approval_actions:
                    text = f"读取{original[1]}的邮件第{attachment_selection[1]}个附件内容"
            if text.strip() == attachment_selection[0]:
                return TaskResult(str(uuid4()), "waiting_input",
                                  "附件列表已不可用；请重新说明邮件线索和附件编号。")
        task_id = self.harness.append_turn(session_id, user_ref, text)
        return self._show_model_switch(session_id, user_ref,
                                       self.harness.continue_task(session_id, user_ref, task_id))

    def _show_model_switch(self, session_id: str, user_ref: str,
                           result: TaskResult) -> TaskResult:
        routes = self.harness.trace(session_id, user_ref, result.task_id)
        switched = next((event for event in routes if event.event_type == "model.route"
                         and event.status == "fallback" and event.skill != "unidentified"), None)
        if switched is None:
            selected = next((event for event in routes if event.event_type == "model.route"
                             and event.status == "selected"), None)
            if selected is None:
                local_scope = next((event for event in routes if event.event_type == "model.route"
                                    and event.status == "primary"
                                    and event.reason_code == "context_scope"), None)
                if local_scope is None:
                    return result
                return TaskResult(result.task_id, result.state,
                                  "本次规划因上下文范围限制使用本地首选模型。\n" + result.text,
                                  result.transient)
            return TaskResult(result.task_id, result.state,
                              f"本次{'规划' if selected.reason_code in {'planning_default', 'planning_request'} else '普通回答'}使用 {selected.skill}/{selected.tool_id}"
                              f"（{'用户指定' if selected.reason_code in {'user_request', 'planning_request'} else '用户默认'}）。\n"
                              + result.text, result.transient)
        reason = ("主模型不可用" if switched.reason_code == "provider_unavailable"
                  else "主模型输出无效")
        return TaskResult(result.task_id, result.state,
                          f"本次规划曾切换至 {switched.skill}/{switched.tool_id}（{reason}）。\n"
                          + result.text, result.transient)

    def resume(self, session_id: str, user_ref: str, task_id: str) -> TaskResult:
        return self._show_model_switch(session_id, user_ref,
                                       self.harness.continue_task(session_id, user_ref, task_id))

    def invoke(self, request: AgentInvocationV1) -> AgentOutcomeV1:
        request = AgentInvocationV1.from_dict(request.to_dict())
        routes = {
            (CALENDAR_BRIEFING_ID, CALENDAR_BRIEFING_VERSION):
                ("calendar.read", ["calendar-read"], "今天有什么安排", "calendar-briefing"),
            (AI_RESEARCH_BRIEFING_ID, AI_RESEARCH_BRIEFING_VERSION):
                ("ai_research.search", ["ai-research-search", "ai-research-read"],
                 "今天AI领域有什么更新", "ai-research-briefing"),
            (GOAL_REVIEW_ID, GOAL_REVIEW_VERSION):
                ("ai_research.search", ["ai-research-search", "ai-research-read"],
                 "", "goal-review"),
        }
        route = routes.get((request.workflow_id, request.workflow_version))
        if route is None:
            raise ValueError("unregistered Harness workflow")
        tool_id, capabilities, text, notice_type = route
        bound = self.harness._bindings.get(tool_id)
        if bound is None or request.allowed_capabilities != capabilities:
            raise ValueError("workflow capability ceiling mismatch")
        connection = bound[1].connection
        is_goal_review = request.workflow_id == GOAL_REVIEW_ID
        weekly_goal_review = False
        if (request.authorization_context["user_ref"] != connection.user_ref
                or (not is_goal_review and
                    request.authorization_context.get("grant_id") != connection.grant_ref)
                or request.trigger["event_type"] not in ({"schedule.due", "goal.task.completed"}
                      if is_goal_review else {"schedule.due"})
                or not request.trigger["summary"].startswith(
                    request.trigger["event_type"] + ":")):
            raise ValueError("unapproved workflow invocation")
        if is_goal_review:
            references = request.trigger["input_refs"]
            if len(references) != 1 or not re.fullmatch(r"goal:[0-9a-f]{32}", references[0]):
                raise ValueError("invalid Goal review reference")
            goal_id = references[0][5:]
            schedule_id = request.trigger["summary"].split(":", 2)[1]
            repository = Repository(self.harness.store.db)
            schedule = repository.one("schedules", "schedule_id", schedule_id)
            weekly_goal_review = bool(schedule and schedule["expression"].startswith("weekly@"))
            event = repository.one("event_inbox", "event_id", request.trigger["event_id"])
            if (not event or event["schedule_id"] != schedule_id
                    or event["event_type"] != request.trigger["event_type"]
                    or event["source"] != ("goal-task" if event["event_type"] == "goal.task.completed" else "scheduler")
                    or request.trigger["summary"] != (
                        f"{event['event_type']}:{schedule_id}:{event['payload_ref']}")
                    or event["subject_ref"] != goal_id
                    or not repository.valid_goal_task_event(event)):
                raise ValueError("Goal review event binding is invalid")
            if not repository.valid_goal_review(
                    schedule_id, request.authorization_context.get("grant_id", ""),
                    goal_id, self.clock()):
                raise ValueError("Goal review authorization is no longer active")
            goal = self.harness.store.db.execute(
                "SELECT * FROM personal_goals WHERE goal_id=? AND user_ref=?",
                (goal_id, connection.user_ref)).fetchone()
            text = (f"请查询最近AI研究动态，复查目标：{goal['title']}；完成标准：{goal['success_criteria']}；"
                    f"期限：{goal['deadline_note']}。请只用获授权的 AI Research 来源，"
                    "区分已核实事实、用户陈述和未完成事项，并提出下一步。证据不足时不要声称完成。")
        trigger_day = date.fromisoformat(request.trigger["summary"].rsplit(":", 1)[-1])
        if tool_id == "calendar.read":
            c = connection
            authorized = bound[1].grant_checker.active_for(
                c.grant_ref, c.user_ref, c.account_ref, c.calendar_ref)
        else:
            authorized = bound[1].grants.active()
        if not authorized:
            if is_goal_review:
                return AgentOutcomeV1(
                    contract_version=VERSION, invocation_id=request.invocation_id,
                    workflow_run_id=request.workflow_run_id, status="blocked",
                    meaningful=None, result_ref=None, summary=None, selected_skills=[],
                    tool_call_refs=[], observed_effects=[], provenance_refs=[],
                    proposed_notification=None,
                    error={"code": "research_grant_missing", "category": "authorization",
                           "safe_message": "AI Research 来源授权缺失或已撤销；请重新检查独立授权。",
                           "effect_certainty": "no_effect"})
            raise ValueError("workflow grant is not active")
        allowed = ("calendar.read",) if tool_id == "calendar.read" else (
            "ai_research.search", "ai_research.read")
        row = self.harness.store.task_by_invocation(request.invocation_id)
        if row is None:
            session_id = self.harness.create_session(connection.user_ref)
            task_id = self.harness.append_turn(
                session_id, connection.user_ref, text,
                invocation_id=request.invocation_id,
                workflow_run_id=request.workflow_run_id,
                allowed_tools=allowed,
                logical_day=(trigger_day if request.trigger["event_type"] == "goal.task.completed"
                             else trigger_day - timedelta(days=1)).isoformat()
                if tool_id == "ai_research.search" and not weekly_goal_review else None)
        else:
            task_id, session_id = row["task_id"], row["session_id"]
            self.harness._session(session_id, connection.user_ref)
            task = self.harness._task(task_id)
            if (task.workflow_run_id != request.workflow_run_id or task.allowed_tools != allowed
                    or task.current_message != text):
                raise ValueError("invocation binding mismatch")
        task = self.harness._task(task_id)
        if task.state in {"completed", "blocked"}:
            result = TaskResult(task_id, task.state, task.text)
        else:
            result = self.harness.continue_task(session_id, connection.user_ref, task_id)
        task = self.harness._task(task_id)
        completed = result.state == "completed"
        if is_goal_review and any(
                observation.status in {"incomplete", "partial"}
                or observation.result_status != "success"
                or observation.effect_certainty == "unknown"
                for observation in task.observations):
            completed = False
        summary = result.text[:120] if completed else None
        pending = is_goal_review and result.state == "waiting_input"
        failure_code, certainty = "harness_blocked", "unknown" if task.used_tools else "no_effect"
        if is_goal_review and not completed:
            trace = self.harness.trace(session_id, connection.user_ref, task_id)
            if any(item.reason_code == "planner_unavailable" for item in trace):
                failure_code = "provider_unavailable"
                from runtime.goals.execution import current_execution
                execution = current_execution()
                if execution:
                    denied = execution[0].db.execute("SELECT reason FROM goal_control_decisions WHERE run_id=? "
                                                     "ORDER BY decision_id DESC LIMIT 1", (request.workflow_run_id,)).fetchone()
                    if denied and denied[0] in {"BUDGET_CONFIGURATION_REQUIRED", "MODEL_CALL_LIMIT", "COST_UNKNOWN",
                                               "COST_LIMIT", "COST_CURRENCY_MISMATCH", "COST_BOUND_BREACH",
                                               "HISTORICAL_MODEL_USAGE_UNKNOWN", "GOAL_OR_LEASE_INVALID"}:
                        failure_code = denied[0]
            certainty = ("unknown" if any(item.effect_certainty == "unknown" for item in task.observations)
                         else "observed" if task.observations else "no_effect")
        proposal = (NotificationProposalV1(
            VERSION, request.workflow_run_id, notice_type, "normal", [],
            "reviewed scheduled read-only briefing", summary) if completed else None)
        return AgentOutcomeV1(
            contract_version=VERSION, invocation_id=request.invocation_id,
            workflow_run_id=request.workflow_run_id,
            status="completed" if completed else "needs_input" if pending else "blocked",
            meaningful=True if completed else None,
            result_ref=f"harness:{task_id}" if completed else None,
            summary=summary, selected_skills=[bound[0].skill] if task.call_refs else [],
            tool_call_refs=list(task.call_refs),
            observed_effects=sorted(set(task.observed_effects)),
            provenance_refs=list(dict.fromkeys(task.provenance_refs)),
            proposed_notification=proposal,
            input_request={"missing_fields": ["user_context"],
                           "safe_question": "请回到原请求上下文核对缺项，不自动批准动作。"} if pending else None,
            error=None if completed or pending else {"code": failure_code, "category": "execution",
                                          "safe_message": result.text,
                                          "effect_certainty": certainty})
