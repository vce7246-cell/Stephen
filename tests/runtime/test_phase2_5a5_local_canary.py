"""Local-only Phase 2.5A-5 Canary admission tests."""
import unittest
from datetime import datetime, timedelta, timezone

from runtime.database.connection import connect, init_db
from runtime.scope.conversation_budget import (
    CanaryBatchError, create_canary_batch, canary_batch_capacity,
)


class Phase25A5LocalCanaryTests(unittest.TestCase):
    def test_migration_creates_persistent_canary_batch_schema(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        init_db(db)
        db.execute("PRAGMA foreign_keys=OFF")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'conversation_canary%'"
        )}
        self.assertEqual({"conversation_canary_batches"}, tables)
        columns = {row[1] for row in db.execute("PRAGMA table_info(conversation_model_calls)")}
        self.assertIn("canary_batch_id", columns)

    def test_batch_capacity_is_persistent_and_max_calls_is_fail_closed(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        init_db(db)
        db.execute("PRAGMA foreign_keys=OFF")
        now = datetime.now(timezone.utc)
        batch = create_canary_batch(db, user_id="u", project_id=None,
            exact_model_identity="deepseek/deepseek-flash", starts_at=now-timedelta(minutes=1),
            expires_at=now+timedelta(hours=2), max_calls=5,
            max_per_call_amount="0.01", max_total_amount="0.05", currency="USD",
            authorization_ref="fixture")
        db.execute("INSERT INTO conversation_model_budgets "
                   "(budget_id,user_id,scope_type,project_id,exact_model_identity,starts_at,expires_at,max_calls,max_per_call_amount,max_window_amount,currency,authorization_ref,version,status,created_at,updated_at) "
                   "VALUES ('ub','u','user',NULL,'deepseek/deepseek-flash',?,?,5,'0.01','0.05','USD','fixture',1,'active',?,?)",
                   (now.isoformat(), (now+timedelta(hours=2)).isoformat(), now.isoformat(), now.isoformat()))
        db.execute("INSERT INTO harness_sessions(session_id,user_ref,created_at) VALUES ('s','u',?)", (now.isoformat(),))
        self.assertEqual(batch, db.execute(
            "SELECT batch_id FROM conversation_canary_batches").fetchone()[0])
        for _ in range(5):
            db.execute("INSERT INTO conversation_model_calls "
                "(call_id,user_budget_id,user_id,session_id,turn_id,call_ordinal,call_stage,exact_model_identity," 
                "reserved_amount,currency,status,created_at,reserved_at,canary_batch_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,'reserved',?,?,?)",
                (str(_), "ub", "u", "s", str(_), _+1, "planner", "deepseek/deepseek-flash",
                 "0.01", "USD", now.isoformat(), now.isoformat(), batch))
        with self.assertRaises(CanaryBatchError):
            canary_batch_capacity(db, batch, "0.01", "USD", now)

    def test_canary_factory_requires_verified_tokenizer(self):
        from runtime.conversation.wecom_dev import canary_model_client
        from tests.runtime.test_phase2_5a4_local_remediation import fixture_settings
        with self.assertRaises(RuntimeError):
            canary_model_client(fixture_settings(CANARY_TOKENIZER_VERSION="deepseek-v4.1-fixture"),
                                credential_session=lambda: None)

    def test_fake_broker_lease_uses_explicit_duration_and_does_not_auto_renew(self):
        from runtime.credentials.broker import MockCredentialBroker
        from runtime.credentials.contracts import CredentialUseV1
        from runtime.credentials.model_transport import model_resource
        now = [datetime.now(timezone.utc)]
        broker = MockCredentialBroker(lambda *args: True, clock=lambda: now[0],
                                      lease_duration=timedelta(minutes=60))
        metadata = broker.bind_mock(provider="deepseek", local_user_ref="u", account_ref="a",
            client_binding_ref="c", provider_binding_ref="openai-chat-completions/v1",
            granted_scopes=("model.complete",), access_expires_at=now[0]+timedelta(hours=2))
        use = CredentialUseV1(metadata.credential_ref, "u", "a", "deepseek", "c",
            "openai-chat-completions/v1", ("model.complete",),
            model_resource("https://api.deepseek.com", "deepseek-flash"), "call",
            "grant", now[0]+timedelta(hours=2))
        lease = broker.acquire(use)
        self.assertEqual(timedelta(minutes=60), lease.expires_at-now[0])
        now[0] += timedelta(minutes=61)
        self.assertFalse(broker.validate_lease(lease, use).valid)

    def test_tokenizer_contract_counts_wire_body_and_rejects_invalid_result(self):
        from runtime.harness.llm_client import OpenAICompatibleProvider, PLAN_SCHEMA
        from runtime.harness.assistant_instructions import AssistantSnapshot
        class Tokenizer:
            version = "deepseek-v4.1-fixture"
            def count(self, payload):
                return len(payload) // 4
        provider = OpenAICompatibleProvider(
            "https://api.deepseek.com", "deepseek-flash", "fixture-key",
            tokenizer=Tokenizer(), assistant_snapshot=AssistantSnapshot("fixture", "fixture", "", "READY", ""))
        count = provider.input_token_bound({"current_user_message": "hello"}, PLAN_SCHEMA,
                                            max_output_tokens=4096)
        self.assertGreater(count, 0)
        class BadTokenizer:
            def count(self, payload):
                return -1
        bad = OpenAICompatibleProvider("https://api.deepseek.com", "deepseek-flash", "fixture-key",
                                       tokenizer=BadTokenizer(), assistant_snapshot=AssistantSnapshot("fixture", "fixture", "", "READY", ""))
        with self.assertRaises(Exception):
            bad.input_token_bound({}, PLAN_SCHEMA, max_output_tokens=4096)


if __name__ == "__main__":
    unittest.main()
