"""Temporary v1 outcome checkpoint format; old fixture IDs remain read-only."""

from runtime.core.contracts_v1 import (
    AgentOutcomeV1,
    ContractValidationError,
    NotificationProposalV1,
    VERSION,
)


PREFIX = "outcome-json-v1:"
DEMO_TITLE = "Demo daily check: meaningful update"


def encode_outcome(outcome: AgentOutcomeV1) -> str:
    return PREFIX + outcome.to_json()


def decode_outcome(output_ref: str, invocation_id: str, workflow_run_id: str) -> AgentOutcomeV1:
    if not isinstance(output_ref, str):
        raise ContractValidationError("missing outcome reference")
    if output_ref.startswith(PREFIX):
        outcome = AgentOutcomeV1.from_json(output_ref[len(PREFIX):])
        if outcome.invocation_id != invocation_id or outcome.workflow_run_id != workflow_run_id:
            raise ContractValidationError("checkpoint identity mismatch")
        return outcome
    if output_ref not in {"demo-meaningful-v1", "demo-silent-v1"}:
        raise ContractValidationError("unknown legacy outcome reference")
    meaningful = output_ref == "demo-meaningful-v1"
    proposal = None
    if meaningful:
        proposal = NotificationProposalV1(
            contract_version=VERSION,
            source_workflow_run_id=workflow_run_id,
            type="demo-update",
            suggested_priority="normal",
            source_refs=[],
            meaningful_reason="legacy demo fixture has an update",
            safe_summary=DEMO_TITLE,
        )
    return AgentOutcomeV1(
        contract_version=VERSION,
        invocation_id=invocation_id,
        workflow_run_id=workflow_run_id,
        status="completed",
        meaningful=meaningful,
        result_ref=f"mock:{output_ref}",
        summary=DEMO_TITLE if meaningful else None,
        selected_skills=[],
        tool_call_refs=[],
        observed_effects=[],
        provenance_refs=[],
        proposed_notification=proposal,
    )
