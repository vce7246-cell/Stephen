"""Local Mock implementation of the stable Agent Gateway v1 contract."""

from runtime.core.contracts_v1 import (
    AgentInvocationV1,
    AgentOutcomeV1,
    NotificationProposalV1,
    VERSION,
)
from runtime.core.outcome_codec import DEMO_TITLE


class MockAgentGateway:
    def __init__(self, meaningful: bool = True) -> None:
        self.meaningful = meaningful
        self.calls: list[str] = []

    def invoke(self, request: AgentInvocationV1) -> AgentOutcomeV1:
        if not isinstance(request, AgentInvocationV1):
            raise TypeError("AgentInvocationV1 required")
        request = AgentInvocationV1.from_dict(request.to_dict())
        if request.workflow_id != "demo-daily-check" or request.allowed_capabilities != ["mock.agent"]:
            raise ValueError("Mock gateway accepts only the authorized demo workflow")
        self.calls.append(request.invocation_id)
        proposal = None
        if self.meaningful:
            proposal = NotificationProposalV1(
                contract_version=VERSION,
                source_workflow_run_id=request.workflow_run_id,
                type="demo-update",
                suggested_priority="normal",
                source_refs=[],
                meaningful_reason="demo fixture has an update",
                safe_summary=DEMO_TITLE,
            )
        return AgentOutcomeV1(
            contract_version=VERSION,
            invocation_id=request.invocation_id,
            workflow_run_id=request.workflow_run_id,
            status="completed",
            meaningful=self.meaningful,
            result_ref="mock:demo-meaningful-v1" if self.meaningful else "mock:demo-silent-v1",
            summary=DEMO_TITLE if self.meaningful else None,
            selected_skills=[],
            tool_call_refs=[],
            observed_effects=[],
            provenance_refs=[],
            proposed_notification=proposal,
        )
