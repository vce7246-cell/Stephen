"""Scheduled task evidence to the existing Notification Framework."""

from datetime import datetime, timezone

from runtime.core.clock import utc_text
from runtime.core.contracts_v1 import (AgentInvocationV1, AgentOutcomeV1,
                                       NotificationProposalV1, VERSION)
from runtime.database.repositories import Repository
from runtime.tasks.store import (WORKFLOW_ID, WORKFLOW_VERSION, TaskStore,
                                 grant_active)


class TaskReminderGateway:
    def __init__(self, repository: Repository, clock=lambda: datetime.now(timezone.utc)):
        self.repository, self.clock = repository, clock
        self.store = TaskStore(repository.db)

    def invoke(self, request: AgentInvocationV1) -> AgentOutcomeV1:
        request = AgentInvocationV1.from_dict(request.to_dict())
        auth = request.authorization_context
        summary = request.trigger["summary"]
        task_id = summary.rsplit(":", 1)[-1]
        if ((request.workflow_id, request.workflow_version) !=
                (WORKFLOW_ID, WORKFLOW_VERSION)
                or request.allowed_capabilities
                or request.trigger["event_type"] != "schedule.due"
                or summary != f"schedule.due:task:{task_id}:{task_id}"
                or request.notification_context["channel_candidates"] != ["wecom"]
                or not grant_active(self.repository, auth.get("grant_id", ""),
                                    auth["user_ref"], self.clock())):
            raise ValueError("unapproved task reminder invocation")
        task = self.store.get(auth["user_ref"], task_id)
        if task is None or task.grant_id != auth["grant_id"]:
            raise ValueError("task not bound to invocation")
        meaningful = (task.status == "pending" and task.due_time == request.trigger["occurred_at"]
                      and task.due_time <= utc_text(self.clock()))
        message = f"提醒：{task.title}" if meaningful else None
        if message and (len(message.encode("utf-8")) > 1900 or
                        len(message) > request.notification_context["content_limit"]):
            raise ValueError("task reminder exceeds channel limit")
        proposal = (NotificationProposalV1(
            VERSION, request.workflow_run_id, "task-reminder", "normal",
            [f"task:{task_id}"], "due pending task", message)
            if message else None)
        return AgentOutcomeV1(
            contract_version=VERSION, invocation_id=request.invocation_id,
            workflow_run_id=request.workflow_run_id, status="completed",
            meaningful=meaningful, result_ref=f"task:{task_id}",
            summary="task reminder due" if meaningful else "task no longer pending",
            selected_skills=["task-reminder"], tool_call_refs=[],
            observed_effects=[], provenance_refs=[f"task:{task_id}"],
            proposed_notification=proposal)


class TaskAwareAgentGateway:
    def __init__(self, delegate, repository: Repository,
                 clock=lambda: datetime.now(timezone.utc)):
        self.delegate = delegate
        self.tasks = TaskReminderGateway(repository, clock)

    def invoke(self, request: AgentInvocationV1) -> AgentOutcomeV1:
        if request.workflow_id == WORKFLOW_ID:
            return self.tasks.invoke(request)
        return self.delegate.invoke(request)
