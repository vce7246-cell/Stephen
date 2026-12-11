"""Bind model roles for one conversation gateway assembly."""

from copy import copy
from dataclasses import replace

from runtime.harness.llm_client import LLMClient
from runtime.harness.planner import LLMPlanner, ModelOnlyPlanner
from runtime.harness.service import Harness
from runtime.tasks.planner import TaskPlanner


class ConversationModelBinding:
    def __init__(self):
        self._clients = {}

    def bind(self, model):
        """Roles sharing one source client must share the exact budgeted client."""
        if not isinstance(model, LLMClient) or model.conversation_budget_required:
            return model
        key = id(model)
        if key not in self._clients:
            self._clients[key] = model, replace(model, conversation_budget_required=True)
        return self._clients[key][1]

    def _bind_planner(self, planner):
        if isinstance(planner, (TaskPlanner, ModelOnlyPlanner)):
            delegate = self._bind_planner(planner.delegate)
            return planner if delegate is planner.delegate else planner.with_delegate(delegate)
        if isinstance(planner, LLMPlanner):
            return planner.with_models(
                self.bind(planner.model), response_model=self.bind(planner.response_model),
                fallback_model=self.bind(planner.fallback_model),
                independent_response_model=self.bind(planner.independent_response_model))
        return planner

    def bind_agent(self, agent):
        """Adapt a prebuilt agent without replacing its planner or its active sessions."""
        planner = getattr(agent.harness, "planner", None)
        bound = self._bind_planner(planner)
        if bound is planner:
            return agent
        if isinstance(agent.harness, Harness):
            harness = agent.harness.with_planner(bound)
        else:
            # Older injected gateways can supply their own harness implementation.
            harness = copy(agent.harness)
            harness.planner = bound
        local = harness if agent.harness is agent else copy(agent)
        local.harness = harness
        return local
