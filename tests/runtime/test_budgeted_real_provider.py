"""Budgeted OpenAI wire adaptation with synthetic credentials and no network."""
import io
import json
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from runtime.credentials.broker import MockCredentialBroker
from runtime.credentials.contracts import CredentialUseV1
from runtime.harness import llm_client as llm
from runtime.harness.assistant_instructions import AssistantSnapshot
from tests.runtime import test_conversation_model_budget as budget


class BudgetedRealProviderTests(budget.ConversationBudgetTests):
    def install_real_adapter(self):
        self.assertTrue(hasattr(llm, 'ConversationProviderConfig'), 'budgeted real Provider configuration is missing')
        from runtime.credentials.model_transport import BrokerAuthorizedModelTransport, model_resource
        self.opens, self.secret_reads, self.broker_entries = [], [], []
        self.receipt_usage = {'prompt_tokens': 7, 'completion_tokens': 2, 'total_tokens': 9}
        self.receipt_model = 'synthetic-billed-model'
        self.receipt_currency = None
        self.transport_error = None
        self.inspect_request = lambda: None
        self.credential_allowed = True
        now = datetime.now(timezone.utc)
        self.broker = MockCredentialBroker(lambda *args: self.credential_allowed)
        metadata = self.broker.bind_mock(provider='synthetic-provider', local_user_ref=self.user,
            account_ref='synthetic-account', client_binding_ref='synthetic-client',
            provider_binding_ref='openai-chat-completions/v1', granted_scopes=('model.complete',),
            access_expires_at=now+timedelta(minutes=10))
        endpoint = 'https://synthetic.invalid/v1/chat/completions'
        use = CredentialUseV1(metadata.credential_ref, self.user, metadata.account_ref,
            metadata.provider, metadata.client_binding_ref, metadata.provider_binding_ref,
            ('model.complete',), model_resource(endpoint, self.receipt_model), 'per-call',
            'synthetic-credential-grant', now+timedelta(minutes=5))
        fixture = self
        class Secrets:
            def access_token(inner, ref, revision):
                fixture.inspect_request()
                fixture.secret_reads.append((ref, revision))
                return 'synthetic-not-a-secret'
        @contextmanager
        def credential_session():
            self.inspect_request()
            self.broker_entries.append(True)
            yield self.broker, Secrets()
        transport = BrokerAuthorizedModelTransport(credential_session, use, metadata.binding_revision)
        self.config = llm.ConversationProviderConfig(transport=transport, currency='USD',
            input_price_per_token='0.000001', output_price_per_token='0.000002',
            price_source='synthetic fixed-price fixture', pricing_authorization_ref='synthetic-price-approval',
            starts_at=now-timedelta(minutes=1), expires_at=now+timedelta(minutes=5),
            max_input_tokens=100000)
        provider = llm.OpenAICompatibleProvider(endpoint, self.receipt_model, None,
            assistant_snapshot=AssistantSnapshot('Synthetic local instructions', 'fixture', '', 'READY', ''),
            conversation_config=self.config)
        self.wire_provider = provider
        self.client = llm.LLMClient(provider, provider_id=metadata.provider, model_id=self.receipt_model)
        self.grant_project(self.user, self.project.project_id)
        self.gateway = self.runtime.gateway(self.db, (self.cli_adapter,), user_ref=self.user)
        # Every HTTP open is replaced at the transport boundary. Sockets are also denied by the runner.
        def open_request(request, timeout):
            self.inspect_request()
            self.opens.append(json.loads(request.data))
            if self.transport_error:
                raise self.transport_error
            planning = request.data.find(b'candidate_capability') >= 0
            content = (dict(user_intent='Stephen independently chose this route', goal='local task',
                            candidate_capability='DIRECT') if planning else dict(response='budgeted local response'))
            response = dict(model=self.receipt_model, usage=self.receipt_usage,
                choices=[dict(message=dict(content=json.dumps(content)))])
            if self.receipt_currency is not None:
                response['currency'] = self.receipt_currency
            return io.StringIO(json.dumps(response))
        self.addCleanup(patch.stopall)
        self.opener = patch('runtime.credentials.model_transport.request.build_opener').start()
        self.opener.return_value.open.side_effect = open_request

    def test_real_wire_is_reserved_before_credentials_and_settles_each_call(self):
        self.install_real_adapter()
        self.fund()
        def inspect():
            with budget.closing(budget.connect(self.path)) as db:
                self.assertTrue(db.execute("SELECT 1 FROM conversation_model_calls WHERE status='reserved' AND dispatched_at IS NOT NULL").fetchone())
        self.inspect_request = inspect
        self.assertEqual('completed', self.cli('请写一份简短说明').status)
        self.assertEqual(2, len(self.opens))
        self.assertEqual(['planner', 'answer'], [r['call_stage'] for r in self.rows()])
        self.assertEqual(['0.000011', '0.000011'], [r['actual_cost'] for r in self.rows()])
        self.assertEqual(2, len(self.secret_reads))
        self.assertEqual([], self.executor.calls)

    def test_real_adapter_unfunded_never_reads_credentials_or_opens(self):
        self.install_real_adapter()
        self.assertEqual('blocked', self.cli('请整理文案').status)
        self.assertEqual([], self.opens)
        self.assertEqual([], self.secret_reads)
        self.assertEqual([], self.broker_entries)

    def test_real_adapter_usage_uncertainty_stays_unknown_and_is_not_replayed(self):
        self.install_real_adapter()
        self.fund()
        self.receipt_usage = None
        self.cli('请整理文案', message_id='unknown-real-adapter')
        row, = self.rows()
        self.assertEqual('unknown', row['status'])
        self.assertIsNone(row['actual_cost'])
        self.cli('请整理文案', message_id='unknown-real-adapter')
        self.assertEqual('blocked', self.cli('另一条消息').status)
        self.assertEqual(1, len(self.opens))

    def test_real_adapter_user_and_project_counts_each_block_answer(self):
        for side in ('user', 'project'):
            with self.subTest(side=side):
                fixture = BudgetedRealProviderTests()
                fixture.setUp()
                try:
                    fixture.install_real_adapter()
                    fixture.fund(**{side+'_calls': 1})
                    self.assertEqual('blocked', fixture.cli('请提供说明').status)
                    self.assertEqual(1, len(fixture.opens))
                    self.assertEqual('known', fixture.rows()[0]['status'])
                finally:
                    fixture.doCleanups()

    def test_real_adapter_incomplete_and_ambiguous_receipts_are_unknown(self):
        for usage in ({'prompt_tokens': 7}, {'prompt_tokens': 7, 'completion_tokens': 2, 'total_tokens': 10},
                      {'prompt_tokens': True, 'completion_tokens': 2, 'total_tokens': 3},
                      {'prompt_tokens': 7, 'completion_tokens': 2, 'total_tokens': 9,
                       'prompt_tokens_details': {'cached_tokens': 1}}):
            with self.subTest(usage=usage):
                fixture = BudgetedRealProviderTests()
                fixture.setUp()
                try:
                    fixture.install_real_adapter()
                    fixture.fund()
                    fixture.receipt_usage = usage
                    fixture.cli('请说明')
                    self.assertEqual('unknown', fixture.rows()[0]['status'])
                    self.assertEqual('waiting_input', fixture.cli('继续').status)
                    self.assertEqual('blocked', fixture.cli('请写另一段说明').status)
                    self.assertEqual(1, len(fixture.opens))
                finally:
                    fixture.doCleanups()

    def test_real_adapter_wrong_currency_or_returned_model_is_unknown(self):
        for field, value in (('receipt_currency', 'CNY'), ('receipt_model', 'different-model')):
            with self.subTest(field=field):
                fixture = BudgetedRealProviderTests()
                fixture.setUp()
                try:
                    fixture.install_real_adapter()
                    fixture.fund()
                    setattr(fixture, field, value)
                    fixture.cli('请说明')
                    self.assertEqual('unknown', fixture.rows()[0]['status'])
                    self.assertIsNone(fixture.rows()[0]['actual_cost'])
                finally:
                    fixture.doCleanups()

    def test_real_adapter_exception_and_timeout_cannot_be_free(self):
        for error in (OSError('synthetic private body'), TimeoutError('synthetic timeout')):
            with self.subTest(error=type(error).__name__):
                fixture = BudgetedRealProviderTests()
                fixture.setUp()
                try:
                    fixture.install_real_adapter()
                    fixture.fund()
                    fixture.transport_error = error
                    self.assertEqual('blocked', fixture.cli('请说明').status)
                    row = dict(fixture.rows()[0])
                    self.assertEqual('unknown', row['status'])
                    self.assertIsNone(row['actual_cost'])
                    self.assertNotIn(str(error), str(row))
                    self.assertEqual('blocked', fixture.cli('再试一次').status)
                    self.assertEqual(1, len(fixture.opens))
                finally:
                    fixture.doCleanups()

    def test_real_adapter_cannot_dispatch_without_budget_context(self):
        self.install_real_adapter()
        with self.assertRaises(llm.LLMClientError):
            self.wire_provider.complete({}, llm.PLAN_SCHEMA, timeout=1, max_output_tokens=30)
        with self.assertRaises(llm.LLMClientError):
            self.client.complete_plan({})
        from runtime.credentials.contracts import CredentialRejected
        with self.assertRaises(CredentialRejected):
            self.config.transport.complete(self.wire_provider.endpoint, self.wire_provider.model, b'{}',
                call_id='not-reserved', user_ref=self.user, provider_id='synthetic-provider', timeout=1)
        self.assertEqual([], self.opens)
        self.assertEqual([], self.secret_reads)

    def test_real_adapter_parent_rechecked_before_any_credentials(self):
        self.install_real_adapter()
        self.fund()
        from runtime.scope.conversation_budget import ConversationBudget
        original = ConversationBudget.mark_dispatched
        def revoke_before_dispatch(control, *args, **kwargs):
            self.revoke()
            return original(control, *args, **kwargs)
        with patch.object(ConversationBudget, 'mark_dispatched', revoke_before_dispatch):
            self.assertEqual('blocked', self.cli('请说明').status)
        self.assertEqual([], self.secret_reads)
        self.assertEqual([], self.broker_entries)
        self.assertEqual('unknown', self.rows()[0]['status'])

    def test_real_adapter_credential_revocation_is_fail_closed(self):
        self.install_real_adapter()
        self.fund()
        self.credential_allowed = False
        self.assertEqual('blocked', self.cli('请说明').status)
        self.assertEqual([], self.secret_reads)
        self.assertEqual([], self.opens)
        self.assertEqual('unknown', self.rows()[0]['status'])

    def test_real_adapter_price_expiry_blocks_before_credentials(self):
        self.install_real_adapter()
        self.fund()
        later = datetime.now(timezone.utc)+timedelta(hours=1)
        with patch('runtime.harness.llm_client.datetime') as clock:
            clock.now.return_value = later
            self.assertEqual('blocked', self.cli('请说明').status)
        self.assertEqual([], self.opens)
        self.assertEqual([], self.broker_entries)

    def test_real_adapter_repeated_settlement_does_not_change_bill(self):
        self.install_real_adapter()
        self.fund()
        self.cli('请说明')
        row = dict(self.rows()[0])
        from runtime.scope.conversation_budget import ConversationBudget
        control = object.__new__(ConversationBudget)
        control.db = self.db
        control.finish_model(row['call_id'], '0', 'USD', datetime.now(timezone.utc), outcome='completed')
        self.assertEqual(row, dict(self.rows()[0]))

    def test_real_adapter_cli_and_simulated_wecom_have_same_budget_effect(self):
        self.install_real_adapter()
        self.fund()
        self.assertEqual('completed', self.cli('请整理普通文案').status)
        self.assertEqual('completed', self.phone('请整理普通文案')['status'])
        cli_rows, phone_rows = self.rows()[:2], self.rows()[2:]
        self.assertEqual(4, len(self.opens))
        for cli_row, phone_row in zip(cli_rows, phone_rows):
            for field in ('user_budget_id', 'project_budget_id', 'call_ordinal', 'call_stage', 'actual_cost'):
                self.assertEqual(cli_row[field], phone_row[field])
            self.assertNotEqual(cli_row['session_id'], phone_row['session_id'])
        self.revoke()
        self.assertEqual('waiting_input', self.cli('继续').status)
        self.assertEqual('blocked', self.cli('请写另一段说明').status)
        self.assertEqual('blocked', self.phone('请写另一段说明')['status'])
        self.assertEqual(4, len(self.opens))

    def test_real_adapter_missing_or_mismatched_price_never_dispatches(self):
        self.install_real_adapter()
        for changes in ({'input_price_per_token': None}, {'input_price_per_token': 0.1},
                        {'output_price_per_token': '-1'}, {'pricing_authorization_ref': ''}):
            with self.subTest(changes=changes), self.assertRaises((ValueError, TypeError, llm.LLMClientError)):
                llm.OpenAICompatibleProvider(self.wire_provider.endpoint, self.wire_provider.model, None,
                    assistant_snapshot=self.wire_provider.assistant_snapshot,
                    conversation_config=replace(self.config, **changes))
        self.config = replace(self.config, currency='CNY')
        self.wire_provider = llm.OpenAICompatibleProvider(self.wire_provider.endpoint, self.wire_provider.model, None,
            assistant_snapshot=self.wire_provider.assistant_snapshot, conversation_config=self.config)
        self.client = llm.LLMClient(self.wire_provider, provider_id='synthetic-provider', model_id=self.receipt_model)
        self.gateway = self.runtime.gateway(self.db, (self.cli_adapter,), user_ref=self.user)
        self.fund()
        self.assertEqual('blocked', self.cli('请说明').status)
        self.assertEqual([], self.broker_entries)

    def test_real_adapter_bound_breach_records_cost_and_blocks_later(self):
        self.install_real_adapter()
        self.fund()
        self.receipt_usage = {'prompt_tokens': 7, 'completion_tokens': 100000, 'total_tokens': 100007}
        self.cli('请说明')
        row, = self.rows()
        self.assertEqual('known', row['status'])
        self.assertEqual('0.200007', row['actual_cost'])
        self.assertEqual('waiting_input', self.cli('继续').status)
        self.assertEqual('blocked', self.cli('请写另一段说明').status)
        self.assertEqual(1, len(self.opens))

    def test_real_adapter_late_transport_reply_cannot_settle_timeout_twice(self):
        self.install_real_adapter()
        self.client = replace(self.client, timeout=0.05)
        self.gateway = self.runtime.gateway(self.db, (self.cli_adapter,), user_ref=self.user)
        self.fund()
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        open_request = self.opener.return_value.open.side_effect
        def delayed(*args, **kwargs):
            entered.set()
            try:
                release.wait(2)
                return open_request(*args, **kwargs)
            finally:
                finished.set()
        self.opener.return_value.open.side_effect = delayed
        try:
            self.assertEqual('blocked', self.cli('请整理说明').status)
            self.assertTrue(entered.is_set())
            row = dict(self.rows()[0])
            self.assertEqual(('unknown', 'timeout'), (row['status'], row['outcome']))
            self.assertEqual('blocked', self.cli('请写另一段说明').status)
        finally:
            release.set()
        self.assertTrue(finished.wait(2))
        self.assertEqual(row, dict(self.rows()[0]))
        self.assertEqual(1, len(self.opens))

    def test_real_adapter_zero_detail_counters_preserve_reliable_fixed_price(self):
        self.install_real_adapter()
        self.fund()
        self.receipt_usage.update(prompt_tokens_details={'cached_tokens': 0, 'audio_tokens': 0},
            completion_tokens_details={'reasoning_tokens': 0, 'audio_tokens': 0})
        self.assertEqual('completed', self.cli('请整理说明').status)
        self.assertEqual(['0.000011', '0.000011'], [r['actual_cost'] for r in self.rows()])
