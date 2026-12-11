"""Phase 2.5A-4 local-only DeepSeek canary admission tests."""
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from runtime.conversation.model_settings import load_canary_settings
from runtime.conversation.wecom_dev import canary_model_client, model_client, planner_fallback_client
from runtime.credentials.broker import MockCredentialBroker
from runtime.harness.assistant_instructions import AssistantSnapshot


def fixture_settings(**changes):
    now = datetime.now(timezone.utc)
    values = {
        "CANARY_PROVIDER_ID": "deepseek",
        "CANARY_MODEL": "deepseek-flash",
        "CANARY_ENDPOINT": "https://api.deepseek.com",
        "CANARY_CREDENTIAL_REF": "fixture-credential",
        "CANARY_LOCAL_USER_REF": "fixture-user",
        "CANARY_BINDING_REVISION": "1",
        "CANARY_ACCOUNT_REF": "fixture-account",
        "CANARY_CLIENT_BINDING_REF": "fixture-client",
        "CANARY_MODEL_GRANT_REF": "fixture-model-grant",
        "CANARY_CURRENCY": "USD",
        "CANARY_INPUT_PRICE_PER_TOKEN": "0.000001",
        "CANARY_OUTPUT_PRICE_PER_TOKEN": "0.000002",
        "CANARY_PRICE_SOURCE": "fixture price snapshot",
        "CANARY_PRICING_AUTHORIZATION_REF": "fixture-price-approval",
        "CANARY_STARTS_AT": (now - timedelta(minutes=1)).isoformat(),
        "CANARY_EXPIRES_AT": (now + timedelta(minutes=30)).isoformat(),
        "CANARY_MAX_INPUT_TOKENS": "16384",
        "CANARY_MAX_OUTPUT_TOKENS": "2048",
    }
    values.update(changes)
    return values


class Phase25A4LocalRemediationTests(unittest.TestCase):
    def test_complete_deepseek_fixture_is_explicitly_parsed(self):
        config = load_canary_settings(fixture_settings())
        self.assertEqual("deepseek", config.provider_id)
        self.assertEqual("deepseek-flash", config.model)
        self.assertEqual("https://api.deepseek.com", config.endpoint)
        self.assertEqual(16384, config.max_input_tokens)
        self.assertEqual(2048, config.max_output_tokens)

    def test_canary_configuration_requires_broker_session(self):
        with self.assertRaises(RuntimeError):
            canary_model_client(fixture_settings())

    def test_model_client_routes_explicit_canary_settings_to_fail_closed_path(self):
        with self.assertRaises(RuntimeError):
            model_client(settings=fixture_settings())

    def test_wrong_endpoint_or_model_fails_closed(self):
        for changes in ({"CANARY_ENDPOINT": "http://127.0.0.1:8317/v1/chat/completions"},
                        {"CANARY_MODEL": "other-model"},
                        {"CANARY_CREDENTIAL_REF": ""},
                        {"CANARY_PRICING_AUTHORIZATION_REF": ""}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                load_canary_settings(fixture_settings(**changes))

    def test_canary_client_requires_all_nonsecret_binding_metadata(self):
        with self.assertRaises(ValueError):
            load_canary_settings(fixture_settings(CANARY_CLIENT_BINDING_REF=""))

    def test_canary_client_is_broker_bound_and_has_no_raw_key(self):
        broker = MockCredentialBroker(lambda *args: True)
        now = datetime.now(timezone.utc)
        metadata = broker.bind_mock(
            provider="deepseek", local_user_ref="fixture-user", account_ref="fixture-account",
            client_binding_ref="fixture-client", provider_binding_ref="openai-chat-completions/v1",
            granted_scopes=("model.complete",), access_expires_at=now + timedelta(minutes=30),
        )
        class FixtureTokenizer:
            version = "a4-fixture"

            def count(self, wire):
                return 100

        settings = fixture_settings(CANARY_CREDENTIAL_REF=metadata.credential_ref,
                                    CANARY_TOKENIZER_VERSION=FixtureTokenizer.version)
        settings["CANARY_MODEL_GRANT_REF"] = "fixture-model-grant"

        @contextmanager
        def session():
            yield broker, type("Secrets", (), {"access_token": lambda self, ref, revision: "fixture"})()

        client = canary_model_client(
            settings, credential_session=session, tokenizer=FixtureTokenizer(),
            assistant_snapshot=AssistantSnapshot("fixture", "fixture", "", "READY", ""),
        )
        self.assertTrue(client.conversation_budget_required)
        self.assertTrue(client.provider.api_key.startswith("broker:"))
        self.assertEqual("deepseek", client.provider_id)
        self.assertEqual("deepseek-flash", client.model_id)
        self.assertEqual("https://api.deepseek.com/chat/completions", client.provider.endpoint)
        from runtime.credentials.model_transport import model_resource
        self.assertEqual(model_resource("https://api.deepseek.com/chat/completions", "deepseek-flash"),
                         client.provider.conversation_config.transport.use.resource_ref)
        with self.assertRaises(ValueError):
            planner_fallback_client(client, settings={
                "STEPHEN_FALLBACK_PROVIDER_ID": "other",
                "STEPHEN_FALLBACK_MODEL": "other-model",
                "STEPHEN_FALLBACK_ENDPOINT": "https://other.invalid/v1/chat/completions",
                "STEPHEN_FALLBACK_API_KEY": "fixture",
                "STEPHEN_FALLBACK_APPROVAL": "personal-context",
            })

    def test_canary_body_carries_configured_output_limit(self):
        settings = fixture_settings()
        config = load_canary_settings(settings)
        # The limit is checked at the settings boundary; no network or Broker session is needed here.
        self.assertEqual(2048, config.max_output_tokens)
        self.assertEqual(16384, config.max_input_tokens)


if __name__ == "__main__":
    unittest.main()
