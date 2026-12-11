"""Legacy conversation admission, using only temporary fixtures and Mock HTTP."""
import io
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from runtime.conversation.business import business_gateway
from runtime.conversation.wecom_dev import model_client, planner_fallback_client
from runtime.harness import llm_client as llm
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess
from runtime.goals.execution import execution_scope
from runtime.scope.store import ScopeStore
from tests.runtime import test_budgeted_real_provider as real


class LegacyConversationBudgetTests(unittest.TestCase):
    def setUp(self):
        self.f = real.BudgetedRealProviderTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.install_real_adapter()
        self.snapshot = self.f.wire_provider.assistant_snapshot

    def legacy_client(self, **settings):
        values = dict(STEPHEN_PRIMARY_ENDPOINT='http://127.0.0.1:8317/v1/chat/completions',
                      STEPHEN_PRIMARY_API_KEY='synthetic-not-a-secret')
        values.update(settings)
        with patch('runtime.harness.assistant_instructions.get_process_snapshot', return_value=self.snapshot):
            return model_client('synthetic-billed-model', settings=values)

    def test_legacy_factory_unbound_client_never_opens_http(self):
        client = self.legacy_client()
        with self.assertRaises(llm.LLMClientError):
            client.complete_response({'current_user_message': '请整理一份说明'})
        self.assertEqual([], self.f.opens)
        self.assertTrue(client.conversation_budget_required)

    def test_shared_gateway_injected_raw_client_cannot_bypass_budget(self):
        provider = llm.OpenAICompatibleProvider('http://127.0.0.1:8317/v1/chat/completions',
            'synthetic-billed-model', 'synthetic-not-a-secret', assistant_snapshot=self.snapshot)
        client = llm.LLMClient(provider, provider_id='local-proxy', model_id=provider.model)
        ScopeStore(self.f.db).select(self.f.user, None)
        access = PersonalPrimaryAccess(self.f.db)
        key = route_key(client)
        self.assertTrue(access.confirm(self.f.user, key, access.preview(self.f.user, key)))
        gateway = business_gateway(self.f.db, (self.f.cli_adapter,), user_ref=self.f.user,
                                   response_model=client)
        payload = dict(sender_ref='owner', conversation_ref='owner', message_id='unfunded-legacy',
                       text='你好', received_at='2026-11-20T00:00:00+00:00')
        gateway.receive('cli', payload)
        self.assertEqual([], self.f.opens)

    def test_legacy_fallback_without_budget_never_opens_http(self):
        primary = self.legacy_client()
        alternate = planner_fallback_client(primary, settings={
            'STEPHEN_FALLBACK_PROVIDER_ID': 'synthetic-alternate',
            'STEPHEN_FALLBACK_MODEL': 'synthetic-billed-model',
            'STEPHEN_FALLBACK_ENDPOINT': 'https://synthetic.invalid/v1/chat/completions',
            'STEPHEN_FALLBACK_API_KEY': 'synthetic-not-a-secret',
            'STEPHEN_FALLBACK_APPROVAL': 'personal-context'})
        reply = io.StringIO(json.dumps(dict(choices=[dict(message=dict(content='{}'))])))
        with patch('runtime.harness.llm_client.request.urlopen', return_value=reply) as send:
            with self.assertRaises(llm.LLMClientError):
                alternate.complete_plan({})
            send.assert_not_called()
        self.assertTrue(alternate.conversation_budget_required)

    def configured_client(self):
        with patch('runtime.harness.assistant_instructions.get_process_snapshot', return_value=self.snapshot):
            return model_client(self.f.wire_provider.model,
                settings={'STEPHEN_PRIMARY_ENDPOINT': self.f.wire_provider.endpoint},
                conversation_config=self.f.config)

    def bind_configured(self):
        self.f.client = self.configured_client()
        self.f.gateway = self.f.runtime.gateway(self.f.db, (self.f.cli_adapter,), user_ref=self.f.user)

    def test_old_wecom_control_model_assembly_fails_closed(self):
        from runtime.conversation.wecom_dev import create_app
        from runtime.conversation.wecom import VerifiedWeComText
        client = self.legacy_client()
        ScopeStore(self.f.db).select(self.f.user, None)
        access = PersonalPrimaryAccess(self.f.db)
        key = route_key(client)
        self.assertTrue(access.confirm(self.f.user, key, access.preview(self.f.user, key)))
        settings = dict(STEPHEN_PRIMARY_ENDPOINT=client.provider.endpoint,
                        STEPHEN_PRIMARY_API_KEY='synthetic-not-a-secret', RESPONSE_MODEL=client.model_id)
        with patch('runtime.conversation.wecom_dev.load_model_settings', return_value=settings), \
             patch('runtime.harness.assistant_instructions.get_process_snapshot', return_value=self.snapshot), \
             patch('runtime.conversation.wecom_dev.WeComCallbackService') as service:
            create_app(real.budget.Path(self.f.path), None, control_only=True,
                models_path=real.budget.Path('explicit-synthetic.env'),
                wecom_config=self.f.fixture.protocol.config)
            gateway = service.call_args.args[2]()
            try:
                response = gateway.receive('wecom', VerifiedWeComText('old-wecom-budget', 'alice',
                    '你好', '2026-11-20T00:00:00+00:00'))
                self.assertEqual('blocked', response.status)
            finally:
                gateway.store.db.close()
        self.assertEqual([], self.f.opens)

    def test_explicit_broker_factory_and_both_channels_share_budget_chain(self):
        self.bind_configured()
        self.assertTrue(self.f.client.conversation_budget_required)
        self.f.fund()
        self.assertEqual('completed', self.f.cli('请整理普通说明').status)
        self.assertEqual('completed', self.f.phone('请整理普通说明')['status'])
        rows = self.f.rows()
        self.assertEqual(4, len(self.f.opens))
        self.assertEqual(['planner', 'answer', 'planner', 'answer'], [r['call_stage'] for r in rows])
        for first, second in zip(rows[:2], rows[2:]):
            for field in ('user_budget_id', 'project_budget_id', 'call_stage', 'call_ordinal', 'actual_cost'):
                self.assertEqual(first[field], second[field])
            self.assertNotEqual(first['session_id'], second['session_id'])
        self.assertEqual([], self.f.executor.calls)

    def test_broker_or_config_failure_cannot_fall_back_to_raw_key(self):
        self.bind_configured()
        self.f.fund()
        self.f.credential_allowed = False
        self.assertEqual('blocked', self.f.cli('请整理普通说明').status)
        self.assertEqual([], self.f.opens)
        self.assertEqual([], self.f.secret_reads)
        self.assertEqual('unknown', self.f.rows()[0]['status'])
        with patch('runtime.conversation.wecom_dev.OpenAICompatibleProvider',
                   side_effect=llm.LLMClientError('synthetic config failure')) as constructor:
            with self.assertRaises(llm.LLMClientError):
                self.configured_client()
            self.assertEqual(1, constructor.call_count)
            self.assertIsNone(constructor.call_args.args[2])
        self.assertEqual([], self.f.opens)

    def test_budgeted_primary_rejects_raw_fallback_configuration(self):
        primary = self.configured_client()
        with self.assertRaisesRegex(ValueError, 'cannot fall back'):
            planner_fallback_client(primary, settings={'STEPHEN_FALLBACK_MODEL': 'unapproved'})
        self.assertEqual([], self.f.opens)

    def test_factory_missing_config_is_not_a_raw_fallback(self):
        with self.assertRaises(ValueError):
            self.legacy_client(STEPHEN_PRIMARY_API_KEY='')
        with self.assertRaises(ValueError):
            model_client(settings={}, conversation_config=self.f.config)
        self.assertEqual([], self.f.opens)

    def test_factory_does_not_accept_arbitrary_workflow_context(self):
        from unittest.mock import Mock
        control = Mock()
        client = self.legacy_client()
        with execution_scope(control, {'run_id': 'untrusted'}, None, lambda: None):
            with self.assertRaises(llm.LLMClientError):
                client.complete_response({})
        control.reserve_model.assert_not_called()
        self.assertEqual([], self.f.opens)

    def test_goal_factory_client_preserves_real_goal_budget_domain(self):
        from tests.runtime import test_goal_execution_control as review
        fixture = review.GoalExecutionControlTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        control, _ = fixture.configure(model_calls_per_day=1)
        _, run, at = fixture.start()
        token = control.acquire(run, at)
        client = self.legacy_client()
        with execution_scope(control, run, token, lambda: at):
            client.complete_response({})
            with self.assertRaises(llm.LLMClientError):
                client.complete_response({})
        self.assertEqual(1, len(self.f.opens))
        row, = control.model_rows(run['run_id'])
        self.assertEqual('unknown', row['status'])  # Original raw adapter never invents a fee.
        self.assertEqual(9, json.loads(row['usage_json'])['total_tokens'])
        self.assertEqual(0, fixture.db.execute('SELECT count(*) FROM conversation_model_calls').fetchone()[0])

    def test_marked_task_client_preserves_positive_task_budget_domain(self):
        from tests.runtime import test_project_execution_budget as task
        fixture = task.ProjectBudgetContractTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.client = replace(fixture.client, conversation_budget_required=True)
        draft = fixture.authorize()
        result = fixture.prepare()
        detail = fixture.f.service().budget_detail(fixture.f.user, fixture.f.pid, draft['budget_id'])
        self.assertEqual('ready', result['status'])
        self.assertEqual(1, fixture.provider.calls)
        self.assertEqual('0.02', detail['known_cost'])
        self.assertEqual('known', detail['calls'][0]['status'])
        self.assertEqual(0, fixture.db.execute('SELECT count(*) FROM conversation_model_calls').fetchone()[0])

    def test_shared_agent_binds_all_roles_without_changing_the_source_planner(self):
        from runtime.harness import Harness, HarnessGateway, HarnessStore, LLMPlanner
        from runtime.harness.planner import ModelOnlyPlanner
        from runtime.tasks.planner import TaskPlanner

        provider = real.budget.FakeProvider()
        primary = llm.LLMClient(provider, model_id='planning')
        answer = replace(primary, model_id='answer')
        alternate = replace(primary, model_id='alternate')
        planner = LLMPlanner(primary, response_model=answer, fallback_model=alternate,
                             independent_response_model=alternate)
        wrapped = ModelOnlyPlanner(primary, answer, lambda _: True)
        wrapped.delegate = planner
        source = HarnessGateway(Harness(TaskPlanner(wrapped), store=HarnessStore(self.f.db),
            model_only_user_ref=self.f.user, model_only_allowed=lambda _: True))
        scopes = [business_gateway(self.f.db, (self.f.cli_adapter,), user_ref=self.f.user, agent=source,
                                   planner_model=primary, planner_fallback=alternate, response_model=answer).agent
                  for _ in range(2)]
        roles = dict(model=primary, response_model=answer, fallback_model=alternate,
                     independent_response_model=alternate)
        leaves = [scope.harness.planner.delegate.delegate for scope in scopes]
        self.assertIsNot(leaves[0], leaves[1])
        for scope, bound in zip(scopes, leaves):
            self.assertIs(bound.model, scope.planner_model)
            self.assertIs(bound.response_model, scope.response_model)
            self.assertIs(bound.fallback_model, scope.planner_fallback)
            self.assertIs(bound.independent_response_model, bound.fallback_model)
            for field, original in roles.items():
                client = getattr(bound, field)
                self.assertIs(original, getattr(planner, field))
                self.assertFalse(original.conversation_budget_required)
                self.assertIs(original.provider, client.provider)
                self.assertEqual(original.model_id, client.model_id)
                self.assertTrue(client.conversation_budget_required)
            with self.assertRaises(llm.LLMClientError):
                bound.response_model.complete_response({'current_user_message': '你好'})
        self.assertEqual([], provider.calls)

    def test_reused_orchestration_agent_keeps_its_original_context_filter(self):
        from runtime.conversation.adapter import LocalMockAdapter

        client = replace(self.f.client, conversation_budget_required=False)
        shared = real.budget.make_agent(self.f.db, self.f.user, client)
        original_filter = shared.harness.context_filter
        entries = []
        with patch.object(self.f.runtime, 'agent_factory', return_value=shared):
            for channel in ('cli', 'wecom'):
                adapter = LocalMockAdapter({'owner': self.f.user}, channel=channel)
                entry = self.f.runtime.gateway(self.f.db, (adapter,), user_ref=self.f.user)
                entries.append(entry)
            for channel, entry in zip(('cli', 'wecom'), entries):
                reply = entry.receive(channel, dict(sender_ref='owner', conversation_ref='owner',
                    message_id=channel, text='请整理一份说明', received_at='2026-11-20T00:00:00+00:00'))
                self.assertEqual('blocked', reply.status)
                self.assertIs(shared.harness.context_filter, original_filter)
        self.assertIs(shared.harness.planner.model, client)
        self.assertIs(shared.harness.planner.response_model, client)
        self.assertIsNot(entries[0].agent.harness, entries[1].agent.harness)
        self.assertEqual([], self.f.opens)

    def test_unknown_on_shared_factory_is_not_released_or_replayed(self):
        self.bind_configured()
        self.f.fund()
        self.f.receipt_usage = None
        self.assertEqual('blocked', self.f.cli('请整理普通说明', message_id='factory-unknown').status)
        row = dict(self.f.rows()[0])
        self.assertEqual('unknown', row['status'])
        self.f.cli('请整理普通说明', message_id='factory-unknown')
        self.assertEqual('blocked', self.f.phone('请写另一段说明')['status'])
        self.assertEqual(1, len(self.f.opens))
        self.assertEqual(row, dict(self.f.rows()[0]))

    def test_claimed_turn_closes_client_hidden_in_agent_callback(self):
        from runtime.conversation.control import ControlAgent
        from runtime.harness.service import TaskResult
        provider = llm.OpenAICompatibleProvider('http://127.0.0.1:8317/v1/chat/completions',
            'synthetic-billed-model', 'synthetic-not-a-secret', assistant_snapshot=self.snapshot)
        hidden_client = llm.LLMClient(provider)
        class CallbackAgent(ControlAgent):
            def interactive(inner, session, user, text):
                inner.turns(session, user)
                return TaskResult('synthetic', 'completed', hidden_client.complete_response({}))
        ScopeStore(self.f.db).select(self.f.user, None)
        gateway = business_gateway(self.f.db, (self.f.cli_adapter,), user_ref=self.f.user,
                                   agent=CallbackAgent(self.f.db))
        result = gateway.receive('cli', dict(sender_ref='owner', conversation_ref='owner',
            message_id='callback-admission', text='你好', received_at='2026-11-20T00:00:00+00:00'))
        self.assertEqual([], self.f.opens)
        self.assertNotEqual('completed', result.status)
