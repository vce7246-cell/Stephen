"""Provider-independent contracts for tool adapter execution."""

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION


@dataclass(frozen=True)
class RuntimeToolInvocationV1:
    contract_version: str
    workflow_run_id: str
    agent_invocation_id: str
    workflow_step_key: str
    idempotency_key: str
    tool_call: ToolCallV1

    def __post_init__(self) -> None:
        if self.contract_version != VERSION or not isinstance(self.tool_call, ToolCallV1):
            raise ValueError("unsupported tool invocation contract")
        for name in ("workflow_run_id", "agent_invocation_id", "workflow_step_key", "idempotency_key"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} is required")
        ToolCallV1.from_dict(self.tool_call.to_dict())


@dataclass(frozen=True)
class RuntimeToolOutcomeV1:
    contract_version: str
    workflow_run_id: str
    agent_invocation_id: str
    idempotency_key: str
    result: ToolResultV1
    effect_certainty: str
    retry_disposition: str
    provider_ref: str | None = None

    def __post_init__(self) -> None:
        if self.contract_version != VERSION or not isinstance(self.result, ToolResultV1):
            raise ValueError("unsupported tool outcome contract")
        if self.effect_certainty not in {"no_effect", "observed", "unknown"}:
            raise ValueError("invalid effect certainty")
        if self.retry_disposition not in {"safe_bounded", "requires_review", "do_not_retry"}:
            raise ValueError("invalid retry disposition")


@dataclass(frozen=True)
class AdapterDescriptor:
    tool_id: str
    capability: str
    tool_versions: tuple[str, ...]
    binding_id: str
    provider_version: str
    effects: tuple[str, ...]
    read_only: bool

    def __post_init__(self) -> None:
        values = (self.tool_id, self.capability, self.binding_id, self.provider_version)
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("adapter identity is required")
        if not self.tool_versions or any(not _version(version) for version in self.tool_versions):
            raise ValueError("explicit compatible tool versions are required")
        if len(set(self.tool_versions)) != len(self.tool_versions):
            raise ValueError("duplicate tool version")
        if not self.effects or any(not isinstance(effect, str) or not effect for effect in self.effects):
            raise ValueError("declared effects are required")
        if type(self.read_only) is not bool:
            raise ValueError("read_only must be boolean")
        if self.read_only and not set(self.effects) <= {"read-local", "read-external"}:
            raise ValueError("read-only adapter declares a mutating effect")


def _version(value: str) -> bool:
    return (isinstance(value, str) and len(value.split(".")) == 2
            and all(part.isascii() and part.isdecimal() for part in value.split(".")))


@dataclass(frozen=True)
class GrantDecision:
    allowed: bool
    binding_id: str | None = None
    credential_ref: str | None = None


@dataclass(frozen=True)
class ProviderRequest:
    binding_id: str
    call_id: str
    idempotency_key: str
    resources: tuple[str, ...]
    arguments: dict[str, Any]
    credential_ref: str | None


@dataclass(frozen=True)
class ProviderResponse:
    status: str
    payload: Any
    observed_effects: tuple[str, ...]
    changed_resources: tuple[str, ...]
    provenance: tuple[str, ...]
    effect_certainty: str
    provider_ref: str | None = None
    error_code: str | None = None


@runtime_checkable
class ToolSemanticAdapter(Protocol):
    def prepare(self, call: ToolCallV1, authorization: GrantDecision,
                binding: AdapterDescriptor, idempotency_key: str) -> ProviderRequest: ...

    def normalize(self, call: ToolCallV1, response: ProviderResponse) -> ToolResultV1: ...


@runtime_checkable
class ProviderAdapter(Protocol):
    def execute(self, request: ProviderRequest) -> ProviderResponse: ...


class GrantChecker(Protocol):
    def check(self, invocation: RuntimeToolInvocationV1,
              binding: AdapterDescriptor) -> GrantDecision: ...
