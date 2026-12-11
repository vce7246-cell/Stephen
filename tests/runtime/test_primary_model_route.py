"""Two explicit Stephen model routes; synthetic Broker binding and no network."""
import io
import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from runtime.conversation.model_settings import load_canary_settings
from runtime.conversation.wecom_dev import model_client
from runtime.credentials.broker import MockCredentialBroker
from runtime.credentials.model_transport import model_resource
from runtime.harness.assistant_instructions import AssistantSnapshot
from runtime.harness.llm_client import LLMClientError, PLAN_SCHEMA
from tests.runtime.test_phase2_5a4_local_remediation import fixture_settings


PROXY_ENDPOINT = "http://127.0.0.1:18318/v1/chat/completions"
PROXY_MODEL = "fixture-gpt"


class FixtureTokenizer:
    version = "fixture-wire-v1"

    def count(self, wire):
        return 100


def proxy_settings(**changes):
    values = fixture_settings(CANARY_ENDPOINT=PROXY_ENDPOINT, CANARY_MODEL=PROXY_MODEL,
                              CANARY_TOKENIZER_VERSION=FixtureTokenizer.version)
    del values["CANARY_PROVIDER_ID"]
    return dict(values, **changes)


class PrimaryModelRouteTests(unittest.TestCase):
    def test_proxy_is_default_but_deepseek_remains_explicit(self):
        self.assertEqual("local-proxy", load_canary_settings(proxy_settings()).provider_id)
        explicit = proxy_settings(CANARY_PROVIDER_ID="local-proxy")
        self.assertEqual(PROXY_ENDPOINT, load_canary_settings(explicit).endpoint)
        self.assertEqual("deepseek", load_canary_settings(fixture_settings()).provider_id)
        implicit_deepseek = fixture_settings()
        del implicit_deepseek["CANARY_PROVIDER_ID"]
        with self.assertRaises(ValueError):
            load_canary_settings(implicit_deepseek)

    def test_proxy_rejects_noncanonical_endpoints_other_providers_and_alias_lists(self):
        for change in (
            {"CANARY_ENDPOINT": "http://localhost:18318/v1/chat/completions"},
            {"CANARY_ENDPOINT": "http://127.0.0.1:65536/v1/chat/completions"},
            {"CANARY_ENDPOINT": PROXY_ENDPOINT + "?model=other"},
            {"CANARY_ENDPOINT": "https://api.deepseek.com"},
            {"CANARY_PROVIDER_ID": "other"},
            {"CANARY_PROVIDER_ID": ""},
            {"CANARY_MODEL": "fixture-gpt,other"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                load_canary_settings(proxy_settings(**change))

    def test_proxy_requires_broker_approved_rates_and_matching_counter_without_fallback(self):
        with patch("runtime.conversation.wecom_dev.PROXY_CONFIG") as legacy, \
             patch("runtime.conversation.wecom_dev.load_model_settings") as legacy_settings, \
             patch("runtime.credentials.model_transport.request.build_opener") as opener:
            with self.assertRaises(RuntimeError):
                model_client(settings=proxy_settings())
            for settings, counter in (
                (proxy_settings(), None),
                (proxy_settings(CANARY_TOKENIZER_VERSION=""), FixtureTokenizer()),
                (proxy_settings(CANARY_TOKENIZER_VERSION="mismatch"), FixtureTokenizer()),
                (proxy_settings(CANARY_INPUT_PRICE_PER_TOKEN="0"), FixtureTokenizer()),
            ):
                with self.subTest(counter=counter), self.assertRaises((RuntimeError, LLMClientError)):
                    model_client(settings=settings, credential_session=self.fail, tokenizer=counter)
            opener.assert_not_called()
            legacy.is_file.assert_not_called()
            legacy_settings.assert_not_called()

    def test_missing_counter_or_explicit_settings_cannot_select_a_legacy_route(self):
        with patch("runtime.conversation.wecom_dev.load_model_settings") as legacy, \
             patch("runtime.conversation.wecom_dev.PROXY_CONFIG") as proxy:
            with self.assertRaises(RuntimeError):
                model_client(credential_session=self.fail, tokenizer=FixtureTokenizer())
            with self.assertRaises(RuntimeError):
                model_client(settings=fixture_settings(), credential_session=self.fail)
            legacy.assert_not_called()
            proxy.is_file.assert_not_called()

    def test_both_routes_keep_their_exact_broker_binding_and_cannot_send_without_budget(self):
        for provider_id, config, endpoint in (
            ("local-proxy", proxy_settings(), PROXY_ENDPOINT),
            ("deepseek", fixture_settings(CANARY_TOKENIZER_VERSION=FixtureTokenizer.version),
             "https://api.deepseek.com/chat/completions"),
        ):
            with self.subTest(provider_id=provider_id):
                broker = MockCredentialBroker(lambda *args: True)
                meta = broker.bind_mock(provider=provider_id, local_user_ref="fixture-user", account_ref="fixture-account",
                    client_binding_ref="fixture-client", provider_binding_ref="openai-chat-completions/v1",
                    granted_scopes=("model.complete",), access_expires_at=datetime.now(timezone.utc)+timedelta(minutes=30))
                config["CANARY_CREDENTIAL_REF"] = meta.credential_ref
                entries = []

                @contextmanager
                def session():
                    entries.append(True)
                    yield broker, None

                snapshot = AssistantSnapshot("fixture", "fixture", "", "READY", "")
                with patch("runtime.credentials.model_transport.request.build_opener") as opener, \
                     patch("runtime.harness.assistant_instructions.get_process_snapshot", return_value=snapshot):
                    client = model_client(settings=config, credential_session=session, tokenizer=FixtureTokenizer())
                    self.assertTrue(client.conversation_budget_required)
                    self.assertEqual(provider_id, client.provider_id)
                    use = client.provider.conversation_config.transport.use
                    self.assertEqual(("model.complete",), use.required_scopes)
                    self.assertEqual(model_resource(endpoint, config["CANARY_MODEL"]), use.resource_ref)
                    body = client.provider._request_body({}, PLAN_SCHEMA, 2048)
                    output_key = "max_tokens" if provider_id == "deepseek" else "max_completion_tokens"
                    self.assertEqual(2048, body[output_key])
                    with self.assertRaises(LLMClientError):
                        client.complete_plan({})
                    self.assertEqual([], entries)
                    opener.assert_not_called()

    def test_both_routes_dispatch_through_shared_agent_and_persistent_batch(self):
        from runtime.scope.conversation_budget import create_canary_batch
        from runtime.scope.responder import project_model_identity
        from tests.runtime.test_conversation_model_budget import ConversationBudgetTests

        for provider_id, config, endpoint in (
            ("local-proxy", proxy_settings(), PROXY_ENDPOINT),
            ("deepseek", fixture_settings(CANARY_TOKENIZER_VERSION=FixtureTokenizer.version),
             "https://api.deepseek.com/chat/completions"),
        ):
            with self.subTest(provider_id=provider_id):
                fixture = ConversationBudgetTests()
                fixture.setUp()
                try:
                    now = datetime.now(timezone.utc)
                    broker = MockCredentialBroker(lambda *args: True)
                    meta = broker.bind_mock(provider=provider_id, local_user_ref=fixture.user,
                        account_ref="fixture-account", client_binding_ref="fixture-client",
                        provider_binding_ref="openai-chat-completions/v1", granted_scopes=("model.complete",),
                        access_expires_at=now + timedelta(minutes=30))
                    config.update(CANARY_CREDENTIAL_REF=meta.credential_ref, CANARY_LOCAL_USER_REF=fixture.user)
                    lease_uses, requests = [], []

                    class Secrets:
                        def access_token(self, ref, revision):
                            lease_uses.append((ref, revision))
                            return "synthetic-not-a-secret"

                    @contextmanager
                    def session():
                        yield broker, Secrets()

                    def fake_open(request, timeout):
                        self.assertEqual(endpoint, request.full_url)
                        requests.append(json.loads(request.data))
                        payload = (dict(user_intent="fixture", goal="fixture", candidate_capability="DIRECT")
                                   if len(requests) == 1 else dict(response="本地合成回复"))
                        return io.BytesIO(json.dumps(dict(model=config["CANARY_MODEL"],
                            choices=[dict(message=dict(content=json.dumps(payload)))],
                            usage=dict(prompt_tokens=7, completion_tokens=2, total_tokens=9))).encode())

                    snapshot = AssistantSnapshot("fixture", "fixture", "", "READY", "")
                    with patch("runtime.credentials.model_transport.request.build_opener") as opener, \
                         patch("runtime.harness.assistant_instructions.get_process_snapshot", return_value=snapshot):
                        opener.return_value.open.side_effect = fake_open
                        fixture.client = model_client(settings=config, credential_session=session,
                                                      tokenizer=FixtureTokenizer())
                        fixture.grant_project(fixture.user, fixture.project.project_id)
                        fixture.fund()
                        batch = create_canary_batch(fixture.db, user_id=fixture.user, project_id=fixture.project.project_id,
                            exact_model_identity=project_model_identity(fixture.client), starts_at=now-timedelta(minutes=1),
                            expires_at=now+timedelta(minutes=10), max_calls=2, max_per_call_amount="0.01",
                            max_total_amount="0.02", currency="USD", authorization_ref="fixture")
                        fixture.runtime.canary_batch_id = batch
                        fixture.gateway = fixture.runtime.gateway(fixture.db, (fixture.cli_adapter,), user_ref=fixture.user)
                        first = fixture.cli("请写一份简短说明")
                        self.assertEqual("completed", first.status, (first.text, len(requests), [(row["status"], row["outcome"], row["dispatched_at"]) for row in fixture.rows()]))
                        self.assertEqual("blocked", fixture.cli("请写另一份简短说明").status)
                        self.assertEqual(2, len(requests))
                        self.assertEqual(2, len(lease_uses))
                        rows = fixture.rows()
                        self.assertEqual(["planner", "answer"], [row["call_stage"] for row in rows])
                        self.assertEqual([batch, batch], [row["canary_batch_id"] for row in rows])
                        self.assertEqual(["0.000011", "0.000011"], [row["actual_cost"] for row in rows])
                        self.assertEqual([], fixture.executor.calls)
                finally:
                    fixture.doCleanups()
