"""Fail-closed invocation path between tool semantics and provider execution."""

from runtime.core.contracts_v1 import ToolResultV1, VERSION
from runtime.credentials import CredentialRejected
from runtime.tool_adapters.base import (
    GrantChecker, GrantDecision, ProviderRequest, ProviderResponse,
    RuntimeToolInvocationV1, RuntimeToolOutcomeV1,
)
from runtime.tool_adapters.registry import AdapterRegistryError, ToolAdapterRegistry


class ExternalToolExecutor:
    def __init__(self, registry: ToolAdapterRegistry, grant_checker: GrantChecker) -> None:
        if not callable(getattr(grant_checker, "check", None)):
            raise TypeError("a GrantChecker is required")
        self.registry = registry
        self.grant_checker = grant_checker

    @staticmethod
    def _error(invocation: RuntimeToolInvocationV1, status: str, code: str,
               *, read_occurred: bool = False) -> ToolResultV1:
        return ToolResultV1(
            contract_version=VERSION, call_id=invocation.tool_call.call_id,
            tool_id=invocation.tool_call.tool_id, status=status, data=None,
            observed_effects=["read-external"] if read_occurred else [],
            changed_resources=[], provenance=[], audit={"code": code},
            error={"code": code},
        )

    @staticmethod
    def _outcome(invocation: RuntimeToolInvocationV1, result: ToolResultV1,
                 certainty: str, retry: str, provider_ref: str | None = None) -> RuntimeToolOutcomeV1:
        return RuntimeToolOutcomeV1(
            contract_version=VERSION, workflow_run_id=invocation.workflow_run_id,
            agent_invocation_id=invocation.agent_invocation_id,
            idempotency_key=invocation.idempotency_key, result=result,
            effect_certainty=certainty, retry_disposition=retry, provider_ref=provider_ref,
        )

    def invoke(self, invocation: RuntimeToolInvocationV1, *, capability: str,
               tool_version: str) -> RuntimeToolOutcomeV1:
        if not isinstance(invocation, RuntimeToolInvocationV1):
            raise TypeError("RuntimeToolInvocationV1 required")
        invocation = RuntimeToolInvocationV1(**vars(invocation))
        call = invocation.tool_call
        try:
            resolution = self.registry.resolve(call.tool_id, capability, tool_version)
        except AdapterRegistryError:
            return self._outcome(invocation, self._error(invocation, "denied", "unregistered_tool"),
                                 "no_effect", "do_not_retry")
        binding = resolution.descriptor
        if set(call.expected_effects) != set(binding.effects):
            return self._outcome(invocation, self._error(invocation, "denied", "effect_mismatch"),
                                 "no_effect", "do_not_retry")

        try:
            decision = self.grant_checker.check(invocation, binding)
        except Exception:
            decision = None
        if (not isinstance(decision, GrantDecision) or not decision.allowed
                or decision.binding_id != binding.binding_id):
            return self._outcome(invocation, self._error(invocation, "denied", "grant_denied"),
                                 "no_effect", "do_not_retry")

        try:
            request = resolution.semantic.prepare(call, decision, binding, invocation.idempotency_key)
            if (not isinstance(request, ProviderRequest) or request.binding_id != binding.binding_id
                    or request.call_id != call.call_id or request.idempotency_key != invocation.idempotency_key
                    or request.credential_ref != decision.credential_ref
                    or not set(request.resources) <= set(call.scope["resources"])):
                raise ValueError("provider request exceeds approved call")
        except (ValueError, TypeError, KeyError):
            return self._outcome(invocation, self._error(invocation, "denied", "invalid_mapping"),
                                 "no_effect", "do_not_retry")

        try:
            response = resolution.provider.execute(request)
            if not isinstance(response, ProviderResponse):
                raise TypeError("invalid provider response")
            result = resolution.semantic.normalize(call, response)
            if not isinstance(result, ToolResultV1) or result.call_id != call.call_id or result.tool_id != call.tool_id:
                raise ValueError("result identity mismatch")
            result = ToolResultV1.from_dict(result.to_dict())
            if (result.status != response.status
                    or tuple(result.observed_effects) != response.observed_effects
                    or tuple(result.changed_resources) != response.changed_resources):
                raise ValueError("result contradicts provider evidence")
        except CredentialRejected as exc:
            transient = exc.code in {"oauth_endpoint_unavailable", "refresh_failed"}
            status = "error" if transient or exc.code in {"credential_expired", "lease_expired",
                                                           "credential_unavailable"} else "denied"
            return self._outcome(invocation, self._error(
                invocation, status, exc.code, read_occurred=exc.read_occurred,
            ), "no_effect", "safe_bounded" if transient and binding.read_only else "do_not_retry")
        except Exception:
            certainty = "no_effect" if binding.read_only else "unknown"
            return self._outcome(invocation, self._error(invocation, "error", "provider_unverified"),
                                 certainty, "safe_bounded" if binding.read_only else "requires_review")

        if response.effect_certainty not in {"no_effect", "observed", "unknown"}:
            return self._outcome(invocation, self._error(invocation, "error", "invalid_effect_evidence"),
                                 "unknown", "requires_review")
        mismatch = (not set(result.observed_effects) <= set(call.expected_effects)
                    or binding.read_only and bool(result.changed_resources))
        if (response.effect_certainty == "unknown" or result.status == "partial" or mismatch
                or result.status == "error" and response.effect_certainty == "observed"):
            retry = "requires_review"
        elif result.status == "error" and binding.read_only and response.effect_certainty == "no_effect":
            retry = "safe_bounded"
        else:
            retry = "do_not_retry"
        return self._outcome(invocation, result, response.effect_certainty, retry, response.provider_ref)
