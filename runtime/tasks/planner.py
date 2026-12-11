"""Deterministic Task candidate selection; Harness still validates the candidate."""

from contextvars import ContextVar
from copy import copy

from runtime.harness.service import PlanCandidate
from runtime.tasks.skill import TaskSkill


class TaskPlanner:
    def __init__(self, delegate):
        self.delegate = delegate
        self._used_model = ContextVar("task_planner_used_model", default=False)

    def with_delegate(self, delegate):
        planner = copy(self)
        planner.delegate = delegate
        planner._used_model = ContextVar("task_planner_used_model", default=False)
        return planner

    def route_decision(self):
        route = getattr(self.delegate, "route_decision", None)
        return route() if self._used_model.get() and callable(route) else None

    def propose(self, context):
        self._used_model.set(False)
        choice = TaskSkill.intent(context.current_user_message)
        if (choice == "task.create" and "日程" in context.current_user_message
                and any(phrase in context.current_user_message for phrase in ("安排", "创建"))
                and any(info.tool_id == "calendar.create" for info in context.capability_context)):
            return PlanCandidate("tool", "calendar-write", "calendar.create")
        if choice and any(info.tool_id == choice for info in context.capability_context):
            return PlanCandidate("tool", "task-reminder", choice)
        self._used_model.set(True)
        return self.delegate.propose(context)

    def respond(self, context):
        self._used_model.set(True)
        return self.delegate.respond(context)
