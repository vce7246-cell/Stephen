import copy
import unittest

from runtime.core.contracts_v1 import (
    AgentInvocationV1, AgentOutcomeV1, ApprovedDeliveryV1,
    ContractValidationError, DeliveryReceiptV1, NotificationIntentV1,
    NotificationProposalV1, ToolCallV1, ToolResultV1, WorkflowDefinitionV1,
)


UTC = "2026-09-23T09:00:00+00:00"


def payloads():
    proposal = {
        "contract_version": "1.0", "source_workflow_run_id": "run-1", "type": "brief",
        "suggested_priority": "normal", "source_refs": ["source-1"],
        "meaningful_reason": "new relevant item", "safe_summary": "one item",
    }
    return {
        NotificationProposalV1: proposal,
        AgentInvocationV1: {
            "contract_version": "1.0", "invocation_id": "invoke-1", "workflow_run_id": "run-1",
            "workflow_id": "demo-daily-check", "workflow_version": "1",
            "trigger": {"event_id": "event-1", "event_type": "schedule.due",
                        "occurred_at": UTC, "summary": "daily check", "input_refs": []},
            "goal": "Perform the approved daily check", "expected_result_schema": "agent-outcome/1.0",
            "memory_query_policy": {"categories": [], "purpose": "mock-only"},
            "allowed_capabilities": ["mock.agent"],
            "authorization_context": {"user_ref": "local-demo", "grant_id": "grant-1",
                                      "grant_capabilities": ["mock.agent"],
                                      "workflow_capabilities": ["mock.agent"]},
            "notification_context": {"channel_candidates": ["mock"], "content_limit": 120},
            "correlation_id": "trace-1",
        },
        AgentOutcomeV1: {
            "contract_version": "1.0", "invocation_id": "invoke-1", "workflow_run_id": "run-1",
            "status": "completed", "meaningful": True, "result_ref": "outcome-1",
            "selected_skills": [], "tool_call_refs": [], "observed_effects": [],
            "provenance_refs": [], "proposed_notification": proposal,
        },
        WorkflowDefinitionV1: {
            "contract_version": "1.0", "workflow_id": "demo-daily-check", "version": "1",
            "name": "Demo daily check", "triggers": [{"event_type": "schedule.due", "source": "scheduler"}],
            "precondition_ids": [], "goal_template_id": "demo-goal/1",
            "memory_query_policy": {"categories": [], "purpose": "mock-only"},
            "allowed_capabilities": ["mock.agent"],
            "grant_requirements": {"sources": ["scheduler"], "accounts": [],
                                   "data_classes": ["internal"], "effects": [], "channels": ["mock"]},
            "steps": [{"step_key": "mock-agent", "kind": "agent", "depends_on": [],
                       "input_refs": [], "output_schema": "agent-outcome/1.0",
                       "idempotency_key_template": "{run_id}:mock-agent", "retry_class": "non_retryable"},
                      {"step_key": "mock-notification", "kind": "notification",
                       "depends_on": ["mock-agent"], "input_refs": [],
                       "output_schema": "delivery-receipt/1.0",
                       "idempotency_key_template": "{run_id}:mock", "retry_class": "non_retryable"}],
            "notification_policy_id": "mock-notice/1",
            "retry_policy": {"max_attempts": 0, "backoff": "none", "retryable_codes": []},
            "timeout_policy": {"run_seconds": 60, "step_seconds": 30},
            "concurrency_policy": "forbid-overlap",
        },
        ToolCallV1: {
            "contract_version": "1.0", "call_id": "call-1", "tool_id": "browser.search",
            "skill": "research", "purpose": "find public sources", "arguments": {"query": "public AI news"},
            "scope": {"resources": ["public-web"]}, "data_classification": "public",
            "decision_impact": "low", "expected_effects": ["read-external"],
            "authorization_context": {"user_ref": "local-demo", "grant_id": "grant-1"},
        },
        ToolResultV1: {
            "contract_version": "1.0", "call_id": "call-1", "tool_id": "browser.search",
            "status": "success", "data": {"source_refs": ["source-1"]},
            "observed_effects": ["read-external"], "changed_resources": [],
            "provenance": ["source-1"], "audit": {"decision": "allowed"},
        },
        NotificationIntentV1: {
            "contract_version": "1.0", "notification_id": "notice-1",
            "source_workflow_run_id": "run-1", "automation_grant_id": "grant-1",
            "user_ref": "local-demo", "type": "brief", "priority": "normal", "title": "One update",
            "action_refs": [], "data_classification": "internal", "preferred_channels": ["mock"],
            "deduplication_key": "run-1:mock", "requires_acknowledgement": False,
        },
        ApprovedDeliveryV1: {
            "contract_version": "1.0", "notification_id": "notice-1", "channel": "mock",
            "bound_recipient_ref": "local-demo", "safe_title": "One update",
            "content_classification": "internal", "idempotency_key": "run-1:mock",
        },
        DeliveryReceiptV1: {
            "contract_version": "1.0", "notification_id": "notice-1", "channel": "mock",
            "status": "delivered", "observed_at": UTC, "effect_certainty": "observed",
            "provider_receipt_ref": "mock-receipt-1",
        },
    }


class ContractV1Tests(unittest.TestCase):
    def test_valid_payloads_round_trip(self):
        for model, payload in payloads().items():
            with self.subTest(model=model.__name__):
                instance = model.from_dict(copy.deepcopy(payload))
                self.assertEqual(instance, model.from_json(instance.to_json()))
                self.assertEqual(instance.to_dict(), model.from_dict(instance.to_dict()).to_dict())

    def test_invalid_versions(self):
        for model, payload in payloads().items():
            with self.subTest(model=model.__name__):
                invalid = copy.deepcopy(payload)
                invalid["contract_version"] = "2.0"
                with self.assertRaises(ContractValidationError):
                    model.from_dict(invalid)

    def test_missing_required_fields(self):
        for model, payload in payloads().items():
            with self.subTest(model=model.__name__):
                for field in ("contract_version", next(name for name in payload if name != "contract_version")):
                    invalid = copy.deepcopy(payload)
                    del invalid[field]
                    with self.assertRaisesRegex(ContractValidationError, "missing fields"):
                        model.from_dict(invalid)

    def test_forbidden_capability_escalation(self):
        invalid = payloads()[AgentInvocationV1]
        invalid["allowed_capabilities"] = ["mock.agent", "calendar.create"]
        with self.assertRaisesRegex(ContractValidationError, "forbidden capability escalation"):
            AgentInvocationV1.from_dict(invalid)
        invalid["authorization_context"].pop("grant_capabilities")
        with self.assertRaisesRegex(ContractValidationError, "capability ceilings required"):
            AgentInvocationV1.from_dict(invalid)

    def test_nested_schema_and_outcome_rules(self):
        invocation = payloads()[AgentInvocationV1]
        invocation["trigger"].pop("event_id")
        with self.assertRaisesRegex(ContractValidationError, "trigger missing fields"):
            AgentInvocationV1.from_dict(invocation)
        silent = payloads()[AgentOutcomeV1]
        silent["meaningful"] = False
        with self.assertRaisesRegex(ContractValidationError, "silent outcome"):
            AgentOutcomeV1.from_dict(silent)
        unknown = payloads()[DeliveryReceiptV1]
        unknown["status"] = "unknown"
        with self.assertRaisesRegex(ContractValidationError, "unknown delivery"):
            DeliveryReceiptV1.from_dict(unknown)

    def test_unknown_fields_and_duplicate_json_keys(self):
        payload = payloads()[ToolCallV1]
        payload["provider_secret"] = "not allowed"
        with self.assertRaisesRegex(ContractValidationError, "unknown fields"):
            ToolCallV1.from_dict(payload)
        with self.assertRaisesRegex(ContractValidationError, "duplicate JSON key"):
            NotificationProposalV1.from_json('{"contract_version":"1.0","contract_version":"2.0"}')

    def test_direct_construction_and_invalid_timestamp(self):
        invalid = payloads()[AgentInvocationV1]
        invalid["contract_version"] = "2.0"
        with self.assertRaisesRegex(ContractValidationError, "unsupported contract_version"):
            AgentInvocationV1(**invalid)
        invalid = payloads()[DeliveryReceiptV1]
        invalid["observed_at"] = "2026-09-23T17:00:00+08:00"
        with self.assertRaisesRegex(ContractValidationError, "must be UTC"):
            DeliveryReceiptV1.from_dict(invalid)


if __name__ == "__main__":
    unittest.main()
