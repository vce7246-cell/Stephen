"""Local fake effect for approval tests; never bound by production WeCom."""

import json
import re
from datetime import datetime, timezone

from runtime.approvals.service import ActionProposal
from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.database.repositories import Repository
from runtime.tool_adapters.base import (AdapterDescriptor, GrantDecision,
                                        ProviderRequest, ProviderResponse,
                                        RuntimeToolInvocationV1)
from runtime.tool_adapters.registry import ToolAdapterRegistry
from runtime.tool_adapters.service import ExternalToolExecutor


TOOL_ID = "fake_action.create"
CAPABILITY = "fake-action-create"
WORKFLOW_ID = "fake-action-test"
DESCRIPTOR = AdapterDescriptor(
    tool_id=TOOL_ID, capability=CAPABILITY, tool_versions=("1.0",),
    binding_id="fake-action-v1", provider_version="1.0",
    effects=("write-local",), read_only=False)
_REQUEST = re.compile(r"^创建测试动作[:：]\s*(.{1,120})$")


class FakeActionSemantic:
    def prepare(self, call, authorization, binding, idempotency_key):
        if (set(call.arguments) != {"title"}
                or not isinstance(call.arguments["title"], str)
                or not 1 <= len(call.arguments["title"]) <= 120
                or call.scope != {"resources": ["fake-action-local"]}):
            raise ValueError("invalid fake action")
        return ProviderRequest(binding.binding_id, call.call_id, idempotency_key,
                               ("fake-action-local",), dict(call.arguments), None)

    def normalize(self, call, response):
        return ToolResultV1(
            VERSION, call.call_id, call.tool_id, response.status, response.payload,
            list(response.observed_effects), list(response.changed_resources),
            list(response.provenance), {"category": "fake-action"},
            {"code": response.error_code or "fake_action_error"}
            if response.status == "error" else None)


class FakeActionProvider:
    def __init__(self):
        self.calls = []
        self._responses = {}

    def execute(self, request):
        if request.binding_id != DESCRIPTOR.binding_id or request.credential_ref is not None:
            raise ValueError("fake action is local only")
        if request.idempotency_key not in self._responses:
            self.calls.append(request)
            self._responses[request.idempotency_key] = ProviderResponse(
                "success", {"title": request.arguments["title"]}, ("write-local",),
                (f"fake-action:{request.idempotency_key}",),
                (f"fake-action:{request.idempotency_key}",), "observed")
        return self._responses[request.idempotency_key]


class FakeActionGrantChecker:
    def __init__(self, repository: Repository, grant_id: str, user_id: str,
                 clock=lambda: datetime.now(timezone.utc)):
        self.repository, self.grant_id, self.user_id, self.clock = (
            repository, grant_id, user_id, clock)

    def active(self):
        grant = self.repository.one("automation_grants", "grant_id", self.grant_id)
        if (grant is None or grant["user_ref"] != self.user_id
                or not self.repository.valid_grant(self.grant_id, WORKFLOW_ID, self.clock())):
            return False
        try:
            return json.loads(grant["scope_json"]) == {
                "version": 1, "capabilities": [CAPABILITY]}
        except (TypeError, ValueError):
            return False

    def check(self, invocation, binding):
        allowed = (binding == DESCRIPTOR and self.active()
                   and invocation.tool_call.authorization_context == {
                       "grant_id": self.grant_id, "user_ref": self.user_id})
        return GrantDecision(allowed, DESCRIPTOR.binding_id if allowed else None, None)


class FakeActionCapability:
    tool_id = TOOL_ID
    skill = "fake-action"
    capability = CAPABILITY
    tool_version = "1.0"

    def __init__(self, repository: Repository, user_ref: str, grant_id: str,
                 provider: FakeActionProvider | None = None,
                 clock=lambda: datetime.now(timezone.utc)):
        self.user_ref, self.grant_id = user_ref, grant_id
        self.provider = provider or FakeActionProvider()
        self.grants = FakeActionGrantChecker(repository, grant_id, user_ref, clock)
        self.registry = ToolAdapterRegistry()
        self.registry.register(DESCRIPTOR, FakeActionSemantic(), self.provider)
        self.executor = ExternalToolExecutor(self.registry, self.grants)

    def matches(self, text: str) -> bool:
        return isinstance(text, str) and _REQUEST.fullmatch(text.strip()) is not None

    def propose(self, text: str) -> ActionProposal:
        match = _REQUEST.fullmatch(text.strip()) if isinstance(text, str) else None
        if match is None:
            raise ValueError("unsupported fake action request")
        title = match[1].strip()
        return ActionProposal(TOOL_ID, {"title": title}, f"创建测试动作：{title}")

    def authorized(self, proposal: ActionProposal) -> bool:
        try:
            self.registry.resolve(proposal.action_name, CAPABILITY, "1.0")
        except ValueError:
            return False
        return proposal.action_name == TOOL_ID and self.grants.active()

    def build_invocation(self, proposal: ActionProposal, approval_id: str):
        if not self.authorized(proposal):
            raise PermissionError("fake action Grant or registration unavailable")
        call = ToolCallV1(
            VERSION, approval_id, TOOL_ID, self.skill, "approved fake local action",
            dict(proposal.arguments), {"resources": ["fake-action-local"]},
            "sensitive", "high", ["write-local"],
            {"grant_id": self.grant_id, "user_ref": self.user_ref})
        return RuntimeToolInvocationV1(
            VERSION, f"interactive:{approval_id}", f"interactive:{approval_id}",
            self.skill, approval_id, call)
