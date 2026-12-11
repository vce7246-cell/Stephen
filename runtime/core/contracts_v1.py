"""Provider-independent, JSON-safe contracts for migration phase 1.

These models do not authorize calls. Runtime/Permission Gate must verify the
current Grant, Workflow and Tool Registry again before any real effect.
"""

from __future__ import annotations

import json
import types
from dataclasses import asdict, dataclass, fields, MISSING
from datetime import datetime, timezone
from typing import Any, Protocol, Union, get_args, get_origin, get_type_hints


VERSION = "1.0"
DATA_CLASSES = {"public", "internal", "important", "sensitive", "secret"}
PRIORITIES = {"low", "normal", "high", "urgent"}


class ContractValidationError(ValueError):
    """The payload is not a valid v1 contract object."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractValidationError(message)


def _nonempty(value: str, name: str) -> None:
    _require(type(value) is str and bool(value.strip()), f"{name} must be a non-empty string")


def _strings(value: object, name: str) -> list[str]:
    _require(isinstance(value, list), f"{name} must be a list")
    _require(all(type(item) is str and item.strip() for item in value),
             f"{name} must contain non-empty strings")
    _require(len(value) == len(set(value)), f"{name} must not contain duplicates")
    return value


def _object(value: object, name: str, required: set[str], optional: set[str] = frozenset()) -> dict:
    _require(type(value) is dict, f"{name} must be an object")
    missing = required - value.keys()
    unknown = value.keys() - required - optional
    _require(not missing, f"{name} missing fields: {', '.join(sorted(missing))}")
    _require(not unknown, f"{name} unknown fields: {', '.join(sorted(unknown))}")
    return value


def _utc(value: str, name: str) -> None:
    _require(type(value) is str, f"{name} must be a UTC timestamp string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ContractValidationError(f"{name} must be an ISO 8601 UTC timestamp") from exc
    _require(parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0,
             f"{name} must be UTC")


def _json_value(value: object, name: str) -> None:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ContractValidationError(f"{name} must be JSON-safe") from exc


def _typecheck(value: object, annotation: object, name: str) -> None:
    origin = get_origin(annotation)
    if annotation is Any:
        _json_value(value, name)
    elif origin in (types.UnionType, Union):
        _require(any(_matches(value, item) for item in get_args(annotation)),
                 f"{name} has invalid type")
    elif origin is list:
        _require(type(value) is list, f"{name} must be a list")
        for index, item in enumerate(value):
            _typecheck(item, get_args(annotation)[0], f"{name}[{index}]")
    elif origin is dict:
        _require(type(value) is dict, f"{name} must be an object")
        key_type, value_type = get_args(annotation)
        for key, item in value.items():
            _typecheck(key, key_type, f"{name} key")
            _typecheck(item, value_type, f"{name}.{key}")
    elif annotation in (str, bool, int, float):
        _require(type(value) is annotation, f"{name} must be {annotation.__name__}")
    elif annotation is type(None):
        _require(value is None, f"{name} must be null")
    elif isinstance(annotation, type) and issubclass(annotation, ContractModel):
        _require(type(value) is annotation, f"{name} must be {annotation.__name__}")
    else:
        raise TypeError(f"unsupported contract field type: {annotation!r}")


def _matches(value: object, annotation: object) -> bool:
    try:
        _typecheck(value, annotation, "value")
    except ContractValidationError:
        return False
    return True


def _decode(value: object, annotation: object, name: str) -> object:
    origin = get_origin(annotation)
    if isinstance(annotation, type) and issubclass(annotation, ContractModel):
        if type(value) is dict:
            return annotation.from_dict(value)
    if origin in (types.UnionType, Union):
        for item in get_args(annotation):
            try:
                return _decode(value, item, name)
            except ContractValidationError:
                continue
        raise ContractValidationError(f"{name} has invalid type")
    _typecheck(value, annotation, name)
    return value


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        _require(key not in result, f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str):
    raise ContractValidationError(f"invalid JSON constant: {value}")


class ContractModel:
    def __post_init__(self) -> None:
        hints = get_type_hints(type(self))
        for field in fields(self):
            _typecheck(getattr(self, field.name), hints[field.name], field.name)
        _require(self.contract_version == VERSION,
                 f"unsupported contract_version: {self.contract_version}")

    def to_dict(self) -> dict:
        payload = asdict(self)
        _json_value(payload, type(self).__name__)
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, allow_nan=False)

    @classmethod
    def from_dict(cls, payload: dict):
        _require(type(payload) is dict, f"{cls.__name__} must be an object")
        spec = {field.name: field for field in fields(cls)}
        unknown = payload.keys() - spec.keys()
        missing = {name for name, field in spec.items()
                   if field.default is MISSING and field.default_factory is MISSING and name not in payload}
        _require(not unknown, f"{cls.__name__} unknown fields: {', '.join(sorted(unknown))}")
        _require(not missing, f"{cls.__name__} missing fields: {', '.join(sorted(missing))}")
        hints = get_type_hints(cls)
        kwargs = {name: _decode(value, hints[name], name) for name, value in payload.items()}
        return cls(**kwargs)

    @classmethod
    def from_json(cls, source: str):
        _require(type(source) is str, "JSON source must be a string")
        try:
            payload = json.loads(source, object_pairs_hook=_unique_pairs,
                                 parse_constant=_reject_constant)
        except json.JSONDecodeError as exc:
            raise ContractValidationError("invalid JSON") from exc
        return cls.from_dict(payload)


@dataclass(frozen=True)
class NotificationProposalV1(ContractModel):
    contract_version: str
    source_workflow_run_id: str
    type: str
    suggested_priority: str
    source_refs: list[str]
    meaningful_reason: str
    safe_summary: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.source_workflow_run_id, "source_workflow_run_id")
        _nonempty(self.type, "type")
        _nonempty(self.meaningful_reason, "meaningful_reason")
        _require(self.suggested_priority in PRIORITIES, "invalid suggested_priority")
        _strings(self.source_refs, "source_refs")


@dataclass(frozen=True)
class AgentInvocationV1(ContractModel):
    contract_version: str
    invocation_id: str
    workflow_run_id: str
    workflow_id: str
    workflow_version: str
    trigger: dict[str, Any]
    goal: str
    expected_result_schema: str
    memory_query_policy: dict[str, Any]
    allowed_capabilities: list[str]
    authorization_context: dict[str, Any]
    notification_context: dict[str, Any]
    correlation_id: str
    deadline_at: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("invocation_id", "workflow_run_id", "workflow_id", "workflow_version",
                     "goal", "expected_result_schema", "correlation_id"):
            _nonempty(getattr(self, name), name)
        trigger = _object(self.trigger, "trigger",
                          {"event_id", "event_type", "occurred_at", "summary", "input_refs"})
        for name in ("event_id", "event_type", "summary"):
            _nonempty(trigger[name], f"trigger.{name}")
        _utc(trigger["occurred_at"], "trigger.occurred_at")
        _strings(trigger["input_refs"], "trigger.input_refs")
        policy = _object(self.memory_query_policy, "memory_query_policy",
                         {"categories", "purpose"}, {"project_ref", "limit"})
        _strings(policy["categories"], "memory_query_policy.categories")
        _nonempty(policy["purpose"], "memory_query_policy.purpose")
        if "limit" in policy:
            _require(type(policy["limit"]) is int and policy["limit"] > 0, "invalid memory limit")
        _strings(self.allowed_capabilities, "allowed_capabilities")
        auth = _object(self.authorization_context, "authorization_context", {"user_ref"},
                       {"grant_id", "grant_revision", "confirmation_id", "data_scope_ref",
                        "grant_capabilities", "workflow_capabilities"})
        _nonempty(auth["user_ref"], "authorization_context.user_ref")
        if self.allowed_capabilities:
            _require("grant_capabilities" in auth and "workflow_capabilities" in auth,
                     "capability ceilings required for non-empty allowed_capabilities")
            grant = set(_strings(auth["grant_capabilities"], "grant_capabilities"))
            workflow = set(_strings(auth["workflow_capabilities"], "workflow_capabilities"))
            _require(set(self.allowed_capabilities) <= grant & workflow,
                     "forbidden capability escalation")
        notice = _object(self.notification_context, "notification_context",
                         {"channel_candidates", "content_limit"}, {"quiet_hours_ref"})
        _strings(notice["channel_candidates"], "notification_context.channel_candidates")
        _require(type(notice["content_limit"]) is int and notice["content_limit"] >= 0,
                 "invalid notification content_limit")
        if self.deadline_at is not None:
            _utc(self.deadline_at, "deadline_at")


@dataclass(frozen=True)
class AgentOutcomeV1(ContractModel):
    contract_version: str
    invocation_id: str
    workflow_run_id: str
    status: str
    selected_skills: list[str]
    tool_call_refs: list[str]
    observed_effects: list[str]
    provenance_refs: list[str]
    meaningful: bool | None = None
    result_ref: str | None = None
    summary: str | None = None
    proposed_notification: NotificationProposalV1 | None = None
    confirmation_request: dict[str, Any] | None = None
    input_request: dict[str, Any] | None = None
    proposed_memory_update_refs: list[str] | None = None
    error: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.invocation_id, "invocation_id")
        _nonempty(self.workflow_run_id, "workflow_run_id")
        _require(self.status in {"completed", "needs_confirmation", "needs_input", "blocked", "failed"},
                 "invalid AgentOutcome status")
        for name in ("selected_skills", "tool_call_refs", "observed_effects", "provenance_refs"):
            _strings(getattr(self, name), name)
        if self.proposed_memory_update_refs is not None:
            _strings(self.proposed_memory_update_refs, "proposed_memory_update_refs")
        _require((self.meaningful is not None) == (self.status == "completed"),
                 "meaningful is required only for completed outcomes")
        _require(not (self.meaningful is False and self.proposed_notification is not None),
                 "silent outcome cannot propose a notification")
        if self.proposed_notification is not None:
            _require(self.status == "completed" and self.meaningful is True,
                     "notification proposal requires meaningful completion")
            _require(self.proposed_notification.source_workflow_run_id == self.workflow_run_id,
                     "notification proposal run mismatch")
        if self.status == "needs_confirmation":
            request = _object(self.confirmation_request, "confirmation_request",
                              {"target_ref", "proposed_effects", "expires_at", "required_user_action"})
            _nonempty(request["target_ref"], "confirmation_request.target_ref")
            _strings(request["proposed_effects"], "confirmation_request.proposed_effects")
            _utc(request["expires_at"], "confirmation_request.expires_at")
            _nonempty(request["required_user_action"], "confirmation_request.required_user_action")
        else:
            _require(self.confirmation_request is None, "confirmation_request requires needs_confirmation")
        if self.status == "needs_input":
            request = _object(self.input_request, "input_request", {"missing_fields", "safe_question"})
            _require(bool(_strings(request["missing_fields"], "input_request.missing_fields")),
                     "missing_fields cannot be empty")
            _nonempty(request["safe_question"], "input_request.safe_question")
        else:
            _require(self.input_request is None, "input_request requires needs_input")
        if self.status in {"blocked", "failed"}:
            error = _object(self.error, "error",
                            {"code", "category", "safe_message", "effect_certainty"})
            _nonempty(error["code"], "error.code")
            _require(error["effect_certainty"] in {"no_effect", "observed", "unknown"},
                     "invalid effect_certainty")
        elif self.error is not None:
            _require(False, "error requires blocked or failed")


class AgentGatewayV1(Protocol):
    def invoke(self, request: AgentInvocationV1) -> AgentOutcomeV1: ...


@dataclass(frozen=True)
class WorkflowDefinitionV1(ContractModel):
    contract_version: str
    workflow_id: str
    version: str
    name: str
    triggers: list[dict[str, Any]]
    precondition_ids: list[str]
    goal_template_id: str
    memory_query_policy: dict[str, Any]
    allowed_capabilities: list[str]
    grant_requirements: dict[str, Any]
    steps: list[dict[str, Any]]
    notification_policy_id: str
    retry_policy: dict[str, Any]
    timeout_policy: dict[str, Any]
    concurrency_policy: str
    memory_update_policy_id: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("workflow_id", "version", "name", "goal_template_id", "notification_policy_id"):
            _nonempty(getattr(self, name), name)
        _require(self.concurrency_policy == "forbid-overlap", "unsupported concurrency_policy")
        _require(bool(self.triggers), "at least one trigger required")
        for trigger in self.triggers:
            _object(trigger, "trigger", {"event_type", "source"}, {"predicate_id"})
            _nonempty(trigger["event_type"], "trigger.event_type")
            _nonempty(trigger["source"], "trigger.source")
        _strings(self.precondition_ids, "precondition_ids")
        _strings(self.allowed_capabilities, "allowed_capabilities")
        _object(self.memory_query_policy, "memory_query_policy", {"categories", "purpose"},
                {"project_ref", "limit"})
        _strings(self.memory_query_policy["categories"], "memory_query_policy.categories")
        _object(self.grant_requirements, "grant_requirements",
                {"sources", "accounts", "data_classes", "effects", "channels"})
        for name in ("sources", "accounts", "data_classes", "effects", "channels"):
            _strings(self.grant_requirements[name], f"grant_requirements.{name}")
        _require(bool(self.steps), "at least one step required")
        seen: set[str] = set()
        for step in self.steps:
            _object(step, "step", {"step_key", "kind", "depends_on", "input_refs",
                                   "output_schema", "idempotency_key_template", "retry_class"})
            _nonempty(step["step_key"], "step.step_key")
            _require(step["step_key"] not in seen, "duplicate step_key")
            _require(step["kind"] in {"agent", "confirmation", "notification"}, "invalid step kind")
            _require(set(_strings(step["depends_on"], "step.depends_on")) <= seen,
                     "step dependency must refer to an earlier step")
            _strings(step["input_refs"], "step.input_refs")
            _nonempty(step["output_schema"], "step.output_schema")
            _nonempty(step["idempotency_key_template"], "step.idempotency_key_template")
            _require(step["retry_class"] in {"read_safe", "no_effect_proven", "non_retryable"},
                     "invalid retry_class")
            seen.add(step["step_key"])
        retry = _object(self.retry_policy, "retry_policy",
                        {"max_attempts", "backoff", "retryable_codes"})
        _require(type(retry["max_attempts"]) is int and retry["max_attempts"] >= 0,
                 "invalid max_attempts")
        _nonempty(retry["backoff"], "retry_policy.backoff")
        _strings(retry["retryable_codes"], "retryable_codes")
        timeout = _object(self.timeout_policy, "timeout_policy", {"run_seconds", "step_seconds"})
        for name in ("run_seconds", "step_seconds"):
            _require(type(timeout[name]) is int and timeout[name] > 0, f"invalid {name}")


@dataclass(frozen=True)
class ToolCallV1(ContractModel):
    contract_version: str
    call_id: str
    tool_id: str
    skill: str
    purpose: str
    arguments: dict[str, Any]
    scope: dict[str, Any]
    data_classification: str
    decision_impact: str
    expected_effects: list[str]
    authorization_context: dict[str, Any]

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("call_id", "tool_id", "skill", "purpose"):
            _nonempty(getattr(self, name), name)
        _require(self.data_classification in DATA_CLASSES, "invalid data_classification")
        _require(self.decision_impact in {"low", "high"}, "invalid decision_impact")
        scope = _object(self.scope, "scope", {"resources"}, {"working_directory"})
        _strings(scope["resources"], "scope.resources")
        _strings(self.expected_effects, "expected_effects")
        _require(bool(self.authorization_context), "authorization_context cannot be empty")


@dataclass(frozen=True)
class ToolResultV1(ContractModel):
    contract_version: str
    call_id: str
    tool_id: str
    status: str
    data: Any
    observed_effects: list[str]
    changed_resources: list[str]
    provenance: list[str]
    audit: dict[str, Any]
    error: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.call_id, "call_id")
        _nonempty(self.tool_id, "tool_id")
        _require(self.status in {"success", "partial", "error", "denied", "cancelled"},
                 "invalid ToolResult status")
        for name in ("observed_effects", "changed_resources", "provenance"):
            _strings(getattr(self, name), name)
        if self.status in {"error", "denied"}:
            _require(type(self.error) is dict and bool(self.error.get("code")),
                     "error/denied result requires error.code")


@dataclass(frozen=True)
class NotificationIntentV1(ContractModel):
    contract_version: str
    notification_id: str
    source_workflow_run_id: str
    automation_grant_id: str
    user_ref: str
    type: str
    priority: str
    title: str
    action_refs: list[str]
    data_classification: str
    preferred_channels: list[str]
    deduplication_key: str
    requires_acknowledgement: bool
    body_ref: str | None = None
    collapse_key: str | None = None
    deliver_after_at: str | None = None
    expires_at: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("notification_id", "source_workflow_run_id", "automation_grant_id",
                     "user_ref", "type", "title", "deduplication_key"):
            _nonempty(getattr(self, name), name)
        _require(self.priority in PRIORITIES, "invalid priority")
        _require(self.data_classification in DATA_CLASSES, "invalid data_classification")
        _strings(self.action_refs, "action_refs")
        _require(bool(_strings(self.preferred_channels, "preferred_channels")),
                 "preferred_channels cannot be empty")
        for name in ("deliver_after_at", "expires_at"):
            value = getattr(self, name)
            if value is not None:
                _utc(value, name)


@dataclass(frozen=True)
class ApprovedDeliveryV1(ContractModel):
    contract_version: str
    notification_id: str
    channel: str
    bound_recipient_ref: str
    safe_title: str
    content_classification: str
    idempotency_key: str
    safe_summary: str | None = None
    safe_source_ref: str | None = None
    expires_at: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("notification_id", "channel", "bound_recipient_ref", "safe_title", "idempotency_key"):
            _nonempty(getattr(self, name), name)
        _require(self.content_classification in DATA_CLASSES, "invalid content_classification")
        if self.expires_at is not None:
            _utc(self.expires_at, "expires_at")


@dataclass(frozen=True)
class DeliveryReceiptV1(ContractModel):
    contract_version: str
    notification_id: str
    channel: str
    status: str
    observed_at: str
    effect_certainty: str
    provider_receipt_ref: str | None = None
    retry_after_at: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _nonempty(self.notification_id, "notification_id")
        _nonempty(self.channel, "channel")
        _require(self.status in {"delivered", "failed", "rate_limited", "unknown"},
                 "invalid delivery status")
        _require(self.effect_certainty in {"no_effect", "observed", "unknown"},
                 "invalid effect_certainty")
        _utc(self.observed_at, "observed_at")
        if self.retry_after_at is not None:
            _utc(self.retry_after_at, "retry_after_at")
        if self.status == "delivered":
            _require(self.effect_certainty == "observed" and bool(self.provider_receipt_ref),
                     "delivered requires observed effect and receipt")
        if self.status == "unknown":
            _require(self.effect_certainty == "unknown", "unknown delivery requires unknown effect")


class NotificationGatewayV1(Protocol):
    def deliver(self, intent: NotificationIntentV1, now: datetime) -> DeliveryReceiptV1: ...


class NotificationAdapterV1(Protocol):
    def send(self, delivery: ApprovedDeliveryV1) -> DeliveryReceiptV1: ...


__all__ = [
    "ContractValidationError", "VERSION", "AgentInvocationV1", "AgentOutcomeV1", "AgentGatewayV1",
    "WorkflowDefinitionV1", "ToolCallV1", "ToolResultV1", "NotificationProposalV1",
    "NotificationIntentV1", "ApprovedDeliveryV1", "DeliveryReceiptV1",
    "NotificationGatewayV1", "NotificationAdapterV1",
]
