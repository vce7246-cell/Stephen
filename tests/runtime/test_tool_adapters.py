import unittest

from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.credentials.contracts import CredentialRejected
from runtime.tool_adapters import (
    AdapterDescriptor, AdapterRegistryError, ExternalToolExecutor, FAKE_CALENDAR,
    FakeCalendarProvider, FakeCalendarSemanticAdapter, GrantDecision,
    ProviderResponse, RuntimeToolInvocationV1, ToolAdapterRegistry, fake_calendar_registry,
)


def invocation(tool_id="fake_calendar.read", effects=None, arguments=None):
    call = ToolCallV1(
        contract_version=VERSION, call_id="call-1", tool_id=tool_id,
        skill="calendar", purpose="read the approved fake calendar",
        arguments=arguments or {"calendar_ref": "calendar-1", "start": "2026-09-23",
                                "end": "2026-09-24"},
        scope={"resources": ["calendar-1"]}, data_classification="internal",
        decision_impact="low", expected_effects=effects or ["read-external"],
        authorization_context={"user_ref": "user-1", "grant_id": "grant-1"},
    )
    return RuntimeToolInvocationV1(
        contract_version=VERSION, workflow_run_id="run-1", agent_invocation_id="agent-1",
        workflow_step_key="agent-step", idempotency_key="run-1:call-1", tool_call=call,
    )


class TestGrantChecker:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.calls = []

    def check(self, request, binding):
        self.calls.append((request.tool_call.authorization_context["grant_id"], binding.binding_id))
        if not self.allowed:
            return GrantDecision(allowed=False)
        return GrantDecision(allowed=True, binding_id=binding.binding_id)


class ExternalToolAdapterTests(unittest.TestCase):
    def setUp(self):
        self.provider = FakeCalendarProvider()
        self.registry = fake_calendar_registry(self.provider)
        self.grants = TestGrantChecker()
        self.executor = ExternalToolExecutor(self.registry, self.grants)

    def test_invocation_provider_mapping_and_result_normalization(self):
        outcome = self.executor.invoke(invocation(), capability="fake-calendar-read", tool_version="1.0")
        self.assertEqual(("run-1", "agent-1", "run-1:call-1"),
                         (outcome.workflow_run_id, outcome.agent_invocation_id, outcome.idempotency_key))
        self.assertEqual("success", outcome.result.status)
        self.assertEqual({"events": [{"event_ref": "fake-event-1", "title": "Example"}]},
                         outcome.result.data)
        self.assertEqual(["read-external"], outcome.result.observed_effects)
        self.assertEqual(["fake-calendar:fake-event-1"], outcome.result.provenance)
        self.assertEqual("no_effect", outcome.effect_certainty)
        self.assertEqual("do_not_retry", outcome.retry_disposition)
        request = self.provider.calls[0]
        self.assertEqual("fake-calendar-v1", request.binding_id)
        self.assertEqual("run-1:call-1", request.idempotency_key)
        self.assertEqual(("calendar-1",), request.resources)
        self.assertEqual({"calendar_id": "calendar-1", "time_min": "2026-09-23",
                          "time_max": "2026-09-24"}, request.arguments)
        self.assertIsNone(request.credential_ref)

    def test_permission_denial_never_calls_provider(self):
        self.grants.allowed = False
        outcome = self.executor.invoke(invocation(), capability="fake-calendar-read", tool_version="1.0")
        self.assertEqual("denied", outcome.result.status)
        self.assertEqual("grant_denied", outcome.result.error["code"])
        self.assertEqual("no_effect", outcome.effect_certainty)
        self.assertEqual([], self.provider.calls)
        self.assertEqual([("grant-1", "fake-calendar-v1")], self.grants.calls)

    def test_temporary_refresh_failure_is_not_reauthorization(self):
        class FailingProvider:
            def __init__(self, code):
                self.code = code

            def execute(self, request):
                raise CredentialRejected(self.code)

        for code, status, retry in (
                ('oauth_endpoint_unavailable', 'error', 'safe_bounded'),
                ('refresh_failed', 'error', 'safe_bounded'),
                ('reauth_required', 'denied', 'do_not_retry')):
            with self.subTest(code=code):
                registry = fake_calendar_registry(FailingProvider(code))
                outcome = ExternalToolExecutor(registry, self.grants).invoke(
                    invocation(), capability='fake-calendar-read', tool_version='1.0')
                self.assertEqual(status, outcome.result.status)
                self.assertEqual(code, outcome.result.error['code'])
                self.assertEqual(retry, outcome.retry_disposition)

    def test_unregistered_incompatible_and_effect_mismatch_are_rejected(self):
        self.assertIs(FAKE_CALENDAR, self.registry.lookup("fake-calendar-read", "1.0").descriptor)
        with self.assertRaises(AdapterRegistryError):
            self.registry.lookup("fake-calendar-read", "2.0")
        with self.assertRaises(AdapterRegistryError):
            self.registry.register(FAKE_CALENDAR, FakeCalendarSemanticAdapter(), self.provider)
        for request, capability, version in (
            (invocation(), "unknown", "1.0"),
            (invocation(), "fake-calendar-read", "2.0"),
            (invocation(effects=["write-external"]), "fake-calendar-read", "1.0"),
        ):
            with self.subTest(capability=capability, version=version):
                outcome = self.executor.invoke(request, capability=capability, tool_version=version)
                self.assertEqual("denied", outcome.result.status)
        self.assertEqual([], self.grants.calls)
        self.assertEqual([], self.provider.calls)

    def test_invalid_mapping_and_response_stop_without_claiming_success(self):
        outcome = self.executor.invoke(
            invocation(arguments={"calendar_ref": "other", "start": "a", "end": "b"}),
            capability="fake-calendar-read", tool_version="1.0",
        )
        self.assertEqual("invalid_mapping", outcome.result.error["code"])
        self.assertEqual([], self.provider.calls)

        class MalformedProvider:
            def execute(self, request):
                return ProviderResponse("success", {"items": [{"id": "one", "unexpected": "x"}]},
                                        ("read-external",), (), (), "no_effect")

        registry = fake_calendar_registry(MalformedProvider())
        outcome = ExternalToolExecutor(registry, self.grants).invoke(
            invocation(), capability="fake-calendar-read", tool_version="1.0",
        )
        self.assertEqual("error", outcome.result.status)
        self.assertEqual("provider_unverified", outcome.result.error["code"])
        self.assertEqual("no_effect", outcome.effect_certainty)

    def test_unknown_write_effect_requires_review_not_retry(self):
        class InterruptedProvider:
            def execute(self, request):
                raise TimeoutError("could have written")

        registry = ToolAdapterRegistry()
        registry.register(AdapterDescriptor(
            tool_id="fake_calendar.create", capability="fake-calendar-create",
            tool_versions=("1.0",), binding_id="fake-calendar-v1", provider_version="1.0",
            effects=("write-external",), read_only=False,
        ), FakeCalendarSemanticAdapter(), InterruptedProvider())
        outcome = ExternalToolExecutor(registry, self.grants).invoke(
            invocation(tool_id="fake_calendar.create", effects=["write-external"]),
            capability="fake-calendar-create", tool_version="1.0",
        )
        self.assertEqual("error", outcome.result.status)
        self.assertEqual("unknown", outcome.effect_certainty)
        self.assertEqual("requires_review", outcome.retry_disposition)

    def test_unexpected_read_effect_requires_review(self):
        class UnexpectedEffectProvider:
            def execute(self, request):
                return ProviderResponse(
                    "success", {"items": [{"id": "one", "title": "Example"}]},
                    ("read-external",), ("calendar-1",), (), "observed",
                )

        outcome = ExternalToolExecutor(
            fake_calendar_registry(UnexpectedEffectProvider()), self.grants,
        ).invoke(invocation(), capability="fake-calendar-read", tool_version="1.0")
        self.assertEqual("success", outcome.result.status)
        self.assertEqual(["calendar-1"], outcome.result.changed_resources)
        self.assertEqual("requires_review", outcome.retry_disposition)

    def test_provider_status_cannot_be_normalized_to_success(self):
        class FailedProvider:
            def execute(self, request):
                return ProviderResponse(
                    "error", None, (), (), (), "no_effect", error_code="rate_limited",
                )

        class MisleadingSemantic(FakeCalendarSemanticAdapter):
            def normalize(self, call, response):
                return ToolResultV1(
                    contract_version=VERSION, call_id=call.call_id, tool_id=call.tool_id,
                    status="success", data={}, observed_effects=[], changed_resources=[],
                    provenance=[], audit={},
                )

        registry = ToolAdapterRegistry()
        registry.register(FAKE_CALENDAR, MisleadingSemantic(), FailedProvider())
        outcome = ExternalToolExecutor(registry, self.grants).invoke(
            invocation(), capability="fake-calendar-read", tool_version="1.0",
        )
        self.assertEqual("error", outcome.result.status)
        self.assertEqual("provider_unverified", outcome.result.error["code"])


if __name__ == "__main__":
    unittest.main()
