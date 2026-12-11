"""Structured model decisions; Harness retains all execution authority."""

import json
from copy import copy
from contextvars import ContextVar
from time import perf_counter
from typing import Protocol

from runtime.harness.context import ContextBuilder
from runtime.harness.llm_client import LLMClientError, LLMInputError
from runtime.model_errors import AssistantInstructionError
from runtime.harness.service import HarnessContext, PlanCandidate, StructuredPlanner
from runtime.timing import log_model_attempt, stage


class PlanValidationError(ValueError):
    pass


class PlanSchemaError(PlanValidationError):
    pass


class PlanModel(Protocol):
    def complete_plan(self, input_data: dict) -> str: ...


class ResponseModel(Protocol):
    def complete_response(self, input_data: dict) -> str: ...


class MockPlanner:
    """A deterministic planner for tests and offline fixtures."""

    def __init__(self, *candidates: PlanCandidate):
        self.candidates = list(candidates)
        self.contexts: list[HarnessContext] = []

    def propose(self, context: HarnessContext) -> PlanCandidate:
        self.contexts.append(context)
        return self.candidates.pop(0)


class LLMPlanner:
    """The model returns intent, goal and one candidate capability only."""

    def __init__(self, model: PlanModel, *, response_model: ResponseModel | None = None,
                 fallback_model: PlanModel | None = None,
                 context_builder: ContextBuilder | None = None,
                 fallback: StructuredPlanner | None = None,
                 fallback_context_allowed=None, independent_response_model=None,
                 response_route=None, planning_route=None, response_fallback_allowed=None,
                 agent_decisions=False):
        self._bind_models(model, response_model if response_model is not None else model,
                          fallback_model, independent_response_model)
        self.context_builder = context_builder or ContextBuilder()
        self.fallback = fallback
        self.fallback_context_allowed = fallback_context_allowed
        self.response_route = response_route
        self.planning_route = planning_route
        self.response_fallback_allowed = response_fallback_allowed
        self.agent_decisions = agent_decisions

    def _bind_models(self, model, response_model, fallback_model, independent_response_model):
        if not callable(getattr(model, "complete_plan", None)):
            raise TypeError("plan model must provide complete_plan")
        if fallback_model is not None and not callable(getattr(fallback_model, "complete_plan", None)):
            raise TypeError("fallback model must provide complete_plan")
        self.model = model
        self.response_model = response_model
        self.fallback_model = fallback_model
        self.independent_response_model = independent_response_model
        self._route = ContextVar("planner_route", default=None)
        self._selection = ContextVar("planner_context_selection", default=None)

    def with_models(self, model, *, response_model, fallback_model, independent_response_model):
        """Retain routing and context policy with models and trace state for this assembly."""
        planner = copy(self)
        planner._bind_models(model, response_model, fallback_model, independent_response_model)
        return planner

    def route_decision(self):
        """Current turn route: provider, model, outcome, reason; no prompt content."""
        return self._route.get()

    def context_notice(self):
        selected = self._selection.get()
        if not selected or not any(selected.values()):
            return None
        return ("本次上下文已压缩：最多保留最近 8 条会话与 4 条工具摘要；"
                f"省略会话 {selected['session_turns_omitted']} 条、工具结果 "
                f"{selected['tool_results_omitted']} 条、相关记忆 "
                f"{selected['memories_omitted']} 条；截短会话 "
                f"{selected['session_turns_shortened']} 条、工具摘要 "
                f"{selected['tool_results_shortened']} 条。关键依据请在 Goal/Task/证据中核对。")

    def propose(self, context: HarnessContext) -> PlanCandidate:
        if context.agent_decisions and not self.agent_decisions:
            raise PlanValidationError('interactive decision policy unavailable')
        self._route.set(None)
        self._selection.set(None)
        with stage("context_build"):
            request = self.context_builder.build(context)
        self._selection.set(request.get("context_selection"))
        route = self.planning_route(context, request) if self.planning_route else "primary"
        if route == "denied":
            raise PlanValidationError("independent planning authorization unavailable")
        if route in {"user_default", "user_request"}:
            if self.fallback_model is None:
                raise PlanValidationError("independent planning model unavailable")
            # Only the current request and registered capability IDs cross this route.
            question = context.current_user_message.removeprefix("用独立模型规划：").strip()
            minimal = ContextBuilder().build(HarnessContext(
                question, (), context.capability_context, ()))
            self._route.set((getattr(self.fallback_model, "provider_id", "unidentified"),
                             getattr(self.fallback_model, "model_id", "unidentified"),
                             "selected", "planning_request" if route == "user_request"
                             else "planning_default"))
            try:
                return self._propose_with_model(self.fallback_model, minimal, context)
            except (LLMClientError, PlanSchemaError, PlanValidationError) as exc:
                self._route.set((*self._route.get()[:2], "failed",
                                 "provider_unavailable" if isinstance(exc, LLMClientError)
                                 else "invalid_output"))
                raise
        self._route.set((getattr(self.model, "provider_id", "unidentified"),
                         getattr(self.model, "model_id", "unidentified"), "primary",
                         "context_scope" if route == "primary_scope" else None))
        try:
            return self._propose_with_model(self.model, request, context)
        except LLMInputError:
            self._route.set((getattr(self.model, "provider_id", "unidentified"),
                             getattr(self.model, "model_id", "unidentified"), "failed", "input_limit"))
            raise
        except (LLMClientError, PlanSchemaError) as exc:
            reason = "provider_unavailable" if isinstance(exc, LLMClientError) else "invalid_output"
            self._route.set((getattr(self.model, "provider_id", "unidentified"),
                             getattr(self.model, "model_id", "unidentified"), "failed", reason))
            if (self.fallback_model is not None and
                    (self.fallback_context_allowed is None or
                     self.fallback_context_allowed(context, request))):
                self._route.set((getattr(self.fallback_model, "provider_id", "unidentified"),
                                 getattr(self.fallback_model, "model_id", "unidentified"),
                                 "fallback", reason))
                try:
                    return self._propose_with_model(self.fallback_model, request, context)
                except (LLMClientError, PlanSchemaError):
                    self._route.set((getattr(self.fallback_model, "provider_id", "unidentified"),
                                     getattr(self.fallback_model, "model_id", "unidentified"),
                                     "failed", "fallback_failed"))
                    raise
            if isinstance(exc, LLMClientError) and self.fallback is not None:
                return self.fallback.propose(context)
            raise
        except PlanValidationError:
            self._route.set((getattr(self.model, "provider_id", "unidentified"),
                             getattr(self.model, "model_id", "unidentified"), "failed", "invalid_capability"))
            raise

    @staticmethod
    def _propose_with_model(model: PlanModel, request: dict,
                            context: HarnessContext) -> PlanCandidate:
        started = perf_counter()
        failure_category = "none"
        try:
            with stage("planner_model"):
                raw = model.complete_plan(request)
            return LLMPlanner._candidate(raw, context)
        except LLMInputError:
            failure_category = "input"
            raise
        except LLMClientError:
            failure_category = "provider"
            raise
        except PlanSchemaError:
            failure_category = "schema"
            raise
        except PlanValidationError:
            failure_category = "capability"
            raise
        except Exception:
            failure_category = "internal"
            raise
        finally:
            log_model_attempt("planner", getattr(model, "model_id", "unidentified"),
                              (perf_counter() - started) * 1000, failure_category)

    @staticmethod
    def _candidate(raw: str, context: HarnessContext) -> PlanCandidate:
        if not isinstance(raw, str) or len(raw) > 2048:
            raise PlanSchemaError("invalid plan size")
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise PlanSchemaError("invalid JSON plan") from exc
        if not isinstance(data, dict) or set(data) != {
                "user_intent", "goal", "candidate_capability"}:
            raise PlanSchemaError("unsupported plan schema")
        intent, goal, choice = (data[key] for key in (
            "user_intent", "goal", "candidate_capability"))
        if not all(type(value) is str and value.strip() for value in (intent, goal, choice)):
            raise PlanSchemaError("empty plan field")
        if len(intent) > 300 or len(goal) > 500 or len(choice) > 128:
            raise PlanSchemaError("plan field exceeds limit")
        if context.agent_decisions:
            kinds = {'DIRECT':'direct','CODEX':'codex','CLARIFY':'needs_input','BLOCKED':'blocked'}
            if choice in kinds:
                return PlanCandidate(kinds[choice], response=goal, reason=intent)
            if choice == 'finish' and not context.tool_results:
                return PlanCandidate('direct', reason=intent)
        if choice == "finish":
            return PlanCandidate("finish")
        if choice == "needs_input":
            return PlanCandidate("needs_input", response="请补充完成此任务所需的信息。")
        for capability in context.capability_context:
            if choice == capability.tool_id:
                return PlanCandidate("tool", capability.skill, capability.tool_id,
                                     reason=intent if context.agent_decisions else None)
        raise PlanValidationError("unknown candidate capability")

    def respond(self, context: HarnessContext) -> str:
        self._route.set(None)
        self._selection.set(None)
        route = self.response_route(context) if self.response_route else "primary"
        if route == "denied":
            raise PlanValidationError("independent response authorization unavailable")
        selected = route in {"user_request", "user_default"}
        model = self.independent_response_model if selected else self.response_model
        if not callable(getattr(model, "complete_response", None)):
            raise PlanValidationError("direct response unavailable")
        with stage("context_build"):
            if selected:
                # A separate provider receives this request only; no turns, tools, or memory.
                question = context.current_user_message.removeprefix("用独立模型回答：").strip()
                request = ContextBuilder().build(HarnessContext(question, (), (), ()))
            else:
                request = self.context_builder.build(context)
        self._selection.set(request.get("context_selection"))
        self._route.set((getattr(model, "provider_id", "unidentified"),
                         getattr(model, "model_id", "unidentified"),
                         "selected" if selected else "primary", route if selected else None))
        try:
            return self._respond_with_model(model, request)
        except AssistantInstructionError:
            raise
        except LLMClientError:
            alternate = self.independent_response_model
            if (selected or alternate is None or self.response_fallback_allowed is None
                    or not self.response_fallback_allowed(context)):
                raise
            # Independent response consent covers only the current question.
            minimal = ContextBuilder().build(HarnessContext(
                context.current_user_message, (), (), ()))
            self._selection.set(minimal.get("context_selection"))
            self._route.set((getattr(alternate, "provider_id", "unidentified"),
                             getattr(alternate, "model_id", "unidentified"),
                             "fallback", "provider_unavailable"))
            try:
                return self._respond_with_model(alternate, minimal)
            except (LLMClientError, PlanValidationError):
                self._route.set((*self._route.get()[:2], "failed", "fallback_failed"))
                raise

    def draft_development_plan(self, request, files, sections):
        model = self.response_model
        self._route.set((model.provider_id, model.model_id, "primary", None))
        # Use the existing budgeted Answer call without inheriting conversation history or fallback.
        return self._respond_with_model(model, dict(current_user_message=request,
            planning_sources=files, development_plan_sections=sections))

    def _respond_with_model(self, model, request):
        started = perf_counter()
        failure_category = "none"
        try:
            with stage("planner_model"):
                raw = model.complete_response(request)
            with stage("final_synthesis"):
                return self._validate_response(raw)
        except LLMInputError:
            failure_category = "input"
            self._route.set((*self._route.get()[:2], "failed", "input_limit"))
            raise
        except LLMClientError:
            failure_category = "provider"
            self._route.set((*self._route.get()[:2], "failed", "provider_unavailable"))
            raise
        except PlanValidationError:
            failure_category = "schema"
            self._route.set((*self._route.get()[:2], "failed", "invalid_output"))
            raise
        except Exception:
            failure_category = "internal"
            raise
        finally:
            log_model_attempt("response", getattr(model, "model_id", "unidentified"),
                              (perf_counter() - started) * 1000, failure_category)

    @staticmethod
    def _validate_response(raw: str) -> str:
        if not isinstance(raw, str) or len(raw) > 8192:
            raise PlanValidationError("invalid response size")
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise PlanValidationError("invalid response JSON") from exc
        if (not isinstance(data, dict) or set(data) != {"response"}
                or not isinstance(data["response"], str)
                or not data["response"].strip()
                or len(data["response"]) > 4000):
            raise PlanValidationError("invalid direct response")
        return data["response"]


class ModelOnlyPlanner:
    """One current question to a consented response model; no plan or tools."""

    def __init__(self, planning_model, response_model, allowed, *, reply_history=None,
                 independent_response_model=None, response_route=None):
        self.delegate = LLMPlanner(planning_model, response_model=response_model,
                                   independent_response_model=independent_response_model,
                                   response_route=response_route)
        self.allowed = allowed
        self.reply_history = reply_history

    def with_delegate(self, delegate):
        planner = copy(self)
        planner.delegate = delegate
        return planner

    def propose(self, context):
        return PlanCandidate("needs_input", response="此入口仅支持已授权的普通问答。")

    def respond(self, context):
        if not self.allowed(context.current_user_message):
            raise PlanValidationError("primary response authorization unavailable")
        turns = self.reply_history() if self.reply_history else ()
        minimal = HarnessContext(context.current_user_message, turns, (), ())
        return self.delegate.respond(minimal)

    def route_decision(self):
        return self.delegate.route_decision()

    def context_notice(self):
        return self.delegate.context_notice()
