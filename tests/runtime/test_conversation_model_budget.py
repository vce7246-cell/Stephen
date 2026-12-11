"""Ordinary conversation budget tests; providers and transports are local fakes."""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.conversation.adapter import LocalMockAdapter
from runtime.cli.session import run_session
from runtime.conversation.context_access import ConversationAccess, WORKFLOW
from runtime.conversation.orchestration import ChannelOrchestrationRuntime
from runtime.conversation.wecom import WeComAdapter
from runtime.conversation.wecom_callback import WeComCallbackApp
from runtime.core.clock import utc_text
from runtime.database import connection
from runtime.database.connection import connect
from runtime.goals.execution import ProviderReply
from runtime.harness import Harness, LLMPlanner
from runtime.harness.gateway import HarnessGateway
from runtime.harness.llm_client import LLMClient, PLAN_SCHEMA
from runtime.harness.store import HarnessStore
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess
from runtime.model_errors import LLMClientError
from runtime.scope.conversation_budget import activate_budget, BUDGET_GRANT
from runtime.scope.responder import project_model_identity
from runtime.scope.store import ScopeStore
from tests.runtime import test_codex_orchestration as background
from tests.runtime import test_natural_codex_execution as natural
from tests.runtime import test_harness_mvp as tools


class FakeProvider:
    is_mock = True
    endpoint = 'fake-local'
    api_key = ''
    model = 'budget-test'

    def __init__(self):
        self.calls = []
        self.choice = 'DIRECT'
        self.before_complete = lambda: None
        self.cost, self.currency = '0.02', 'USD'
        self.output = None
        self.preflights = []
        self.bound = dict(amount='0.04', currency='USD', basis='synthetic tariff')

    def preflight(self):
        self.preflights.append('entered')

    def cost_bound(self, prompt, schema, *, max_output_tokens):
        return self.bound

    def complete(self, prompt, schema, *, timeout, max_output_tokens):
        self.calls.append((schema, prompt))
        self.before_complete()
        data = (dict(user_intent='测试决策', goal='待补充验收标准',
                     candidate_capability='finish' if prompt['previous_tool_summaries'] else self.choice) if schema is PLAN_SCHEMA
                else dict(response='本地回复'))
        return ProviderReply(self.output if self.output is not None else json.dumps(data, ensure_ascii=False), cost=self.cost,
                             currency=self.currency, usage={'input_tokens': 7, 'raw': 'not metered'})


class FakeClient(LLMClient):
    is_mock = True


def make_agent(db, user, client, **capabilities):
    options = capabilities or dict(model_only_user_ref=user, model_only_allowed=lambda text: True)
    return HarnessGateway(Harness(LLMPlanner(client, agent_decisions=True),
        agent_decisions=True, store=HarnessStore(db), **options))




CRASH_MESSAGE = dict(sender_ref='owner', conversation_ref='owner', text='请整理一段活动说明',
                     message_id='budget-crash-original')


def crash_child(path, marker, user):
    provider = FakeProvider()
    client = FakeClient(provider, provider_id='mock', model_id=provider.model)
    def stop_inside_provider():
        with Path(marker).open('x', encoding='utf-8') as output:
            json.dump(dict(pid=os.getpid(), calls=len(provider.calls), provider_entered_at=utc_text(datetime.now(timezone.utc))), output)
            output.flush()
            os.fsync(output.fileno())
        os._exit(73)
    provider.before_complete = stop_inside_provider
    with closing(connect(path)) as db, ChannelOrchestrationRuntime(path, background.ControlledExecutor(),
            lambda connection: make_agent(connection, user, client), lambda *args: None) as runtime:
        adapter = LocalMockAdapter({'owner': user}, channel='cli')
        payload = dict(CRASH_MESSAGE, received_at=datetime.now(timezone.utc).isoformat())
        runtime.gateway(db, (adapter,), user_ref=user).receive('cli', payload)
    raise AssertionError('Fake Provider was never entered')


class ConversationBudgetTests(unittest.TestCase):
    def setUp(self):
        self.fixture = natural.NaturalCodexTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db, self.user, self.project = self.fixture.db, self.fixture.user, self.fixture.project
        self.path = self.db.execute('PRAGMA database_list').fetchone()['file']
        self.capabilities = {}
        self.envelopes = {}
        self.provider = FakeProvider()
        self.client = FakeClient(self.provider, provider_id='mock', model_id=self.provider.model)
        self.grant_project(self.user, self.project.project_id)
        self.executor = background.ControlledExecutor(hold=True)
        self.runtime = ChannelOrchestrationRuntime(self.path, self.executor, self.agent, self.fixture.plan)
        self.addCleanup(self.runtime.close)
        self.cli_adapter = LocalMockAdapter({'owner':self.user}, channel='cli')
        self.gateway = self.runtime.gateway(self.db, (self.cli_adapter,), user_ref=self.user)
        adapter = WeComAdapter(self.fixture.protocol.config, self.fixture.outbound)
        self.phone_service = self.runtime.callback_service(adapter, user_ref=self.user)
        self.app = WeComCallbackApp(self.phone_service)
        self.addCleanup(self.close_phone)

    def close_phone(self):
        gateway = getattr(self.phone_service._gateway_local, 'gateway', None)
        if gateway is not None:
            gateway.close()
        self.phone_service.stop()

    def agent(self, db, user=None):
        capabilities = self.capabilities(db) if callable(self.capabilities) else self.capabilities
        return make_agent(db, user or self.user, self.client, **capabilities)

    def grant(self, user, workflow, terms, starts, expires):
        stamp = utc_text(datetime.now(timezone.utc))
        key = uuid4().hex
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,
             valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,'Asia/Shanghai','active',?,?,?,?,?)""",
            (key, workflow, user, json.dumps(terms), '{}', starts, expires, stamp, stamp, stamp))
        return key

    def budget(self, project=None, *, user=None, calls=30, total='10', cap='0.04',
               currency='USD', offset=0):
        now = datetime.now(timezone.utc)
        start, end = utc_text(now+timedelta(minutes=offset-1)), utc_text(now+timedelta(minutes=offset+10))
        terms = dict(scope_type='user' if project is None else 'project', project_id=project,
            exact_model_identity=project_model_identity(self.client), starts_at=start, expires_at=end,
            max_calls=calls, max_per_call_amount=cap, max_window_amount=total, currency=currency, version=1)
        ref = self.grant(user or self.user, BUDGET_GRANT, terms, utc_text(now-timedelta(minutes=2)),
                         utc_text(now+timedelta(hours=1)))
        return activate_budget(self.db, ref, now)

    def fund(self, *, user_calls=30, project_calls=30, user_total='10', project_total='10'):
        return (self.budget(calls=user_calls, total=user_total),
                self.budget(self.project.project_id, calls=project_calls, total=project_total))

    def rows(self, db=None):
        return (self.db if db is None else db).execute(
            'SELECT * FROM conversation_model_calls ORDER BY rowid').fetchall()

    def consent(self, channel, *, conversation=None):
        session = self.db.execute('SELECT harness_session_ref FROM conversation_sessions WHERE channel=? '
            'AND (? IS NULL OR conversation_ref=?)', (channel, conversation, conversation)).fetchone()[0]
        now = datetime.now(timezone.utc)
        self.grant(self.user, WORKFLOW, ConversationAccess(self.db).scope(
            session, self.project.project_id, self.client), utc_text(now-timedelta(seconds=5)),
            utc_text(now+timedelta(minutes=5)))
        return session

    def revoke(self):
        with closing(connect(self.path)) as db:
            ScopeStore(db).disable_model_access(self.user, self.project.project_id)

    def phone(self, text, *, message_id=None, sender='alice'):
        mid = message_id or uuid4().hex
        key = (mid, text, sender)
        if key not in self.envelopes:
            self.envelopes[key] = self.fixture.protocol.callback(text=text, msg_id=mid, sender=sender)
        query, body = self.envelopes[key]
        status, _ = self.fixture.protocol.call_app(self.app, 'POST', query, body)
        self.assertEqual('200 OK', status)
        self.phone_service.process_one()
        row = self.db.execute('SELECT response_json FROM conversation_messages WHERE channel=\'wecom\' '
                              'AND message_id=?', (mid,)).fetchone()
        return json.loads(row[0])

    def grant_project(self, user, project):
        scope = ScopeStore(self.db)
        identity = project_model_identity(self.client)
        code = scope.preview_model_access(user, project, identity)
        self.assertTrue(scope.confirm_model_access(user, project, identity, code))

    def cli(self, text, *, message_id=None, conversation='owner'):
        payload = dict(sender_ref='owner', conversation_ref=conversation, text=text,
                       message_id=message_id or uuid4().hex,
                       received_at=datetime.now(timezone.utc).isoformat())
        response = self.gateway.receive('cli', payload)
        self.gateway.after_reply('cli', payload, response)
        return response

    def test_unfunded_conversation_blocks_before_provider(self):
        reply = self.cli('帮我编写一份每周学习计划文案')
        self.assertEqual([], self.provider.calls, 'Provider was invoked without any budget')
        self.assertEqual([], self.provider.preflights)
        self.assertEqual('blocked', reply.status)
        self.assertEqual([], self.executor.calls)

    def test_provider_is_never_entered_without_committed_reservation(self):
        seen = []

        def inspect():
            with closing(connect(self.path)) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                seen.append('conversation_model_calls' in tables and bool(db.execute(
                    "SELECT 1 FROM conversation_model_calls WHERE status='reserved' AND dispatched_at IS NOT NULL"
                ).fetchone()))

        self.provider.before_complete = inspect
        self.fund()
        self.provider.choice = 'CLARIFY'
        self.assertEqual('waiting_input', self.cli('请确认还缺什么信息').status)
        self.assertNotIn(False, seen, 'Provider entered before a committed reservation')
        self.assertEqual([True], seen)
        row, = self.rows()
        self.assertEqual(('known', '0.02', '0.04', 'USD', 'completed'),
            tuple(row[k] for k in ('status','actual_cost','reserved_amount','currency','outcome')))
        self.assertEqual({'input_tokens': 7}, json.loads(row['normalized_usage']))

    def test_empty_additive_schema(self):
        tables = {row[0] for row in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'conversation_model_%'")}
        self.assertEqual({'conversation_model_budgets','conversation_model_calls'}, tables)
        for table in tables:
            self.assertEqual(0, self.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
        self.assertEqual('ok', self.db.execute('PRAGMA integrity_check').fetchone()[0])
        self.assertIsNone(self.db.execute('PRAGMA foreign_key_check').fetchone())

    def test_direct_planner_and_answer_have_independent_calls_and_dual_budget(self):
        user_budget, project_budget = self.fund()
        result = self.cli('帮我整理一份下个月的学习安排')
        self.assertEqual('completed', result.status)
        self.assertEqual('direct', result.execution_context['decision'])
        self.assertIn('本地回复', result.text)
        first, second = self.rows()
        self.assertEqual(first['turn_id'], second['turn_id'])
        self.assertEqual([1, 2], [first['call_ordinal'], second['call_ordinal']])
        self.assertEqual(['planner', 'answer'], [first['call_stage'], second['call_stage']])
        for row in (first, second):
            self.assertEqual((user_budget, project_budget, self.user, self.project.project_id),
                tuple(row[k] for k in ('user_budget_id','project_budget_id','user_id','project_id')))
            self.assertEqual(('known', '0.02'), (row['status'], row['actual_cost']))
        self.assertEqual(2, len(self.provider.calls))
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM natural_control_approvals').fetchone()[0])

    def assert_second_blocked(self, **budget):
        self.fund(**budget)
        result = self.cli('请写一份简短回复')
        self.assertEqual('blocked', result.status)
        self.assertEqual(1, len(self.provider.calls))
        self.assertEqual(1, len(self.provider.preflights))
        row, = self.rows()
        self.assertEqual(('planner', 'known'), (row['call_stage'], row['status']))
        self.assertEqual([], self.executor.calls)

    def test_user_call_count_blocks_second_call(self):
        self.assert_second_blocked(user_calls=1)

    def test_project_call_count_blocks_second_call(self):
        self.assert_second_blocked(project_calls=1)

    def test_user_window_cost_blocks_second_call(self):
        self.assert_second_blocked(user_total='0.059999999999999999')

    def test_project_window_cost_blocks_second_call(self):
        self.assert_second_blocked(project_total='0.05')

    def test_invalid_or_missing_local_tariff_never_enters_provider(self):
        self.fund()
        for bound in (None, dict(amount='0.04', currency='CNY', basis='fake'),
                      dict(amount='0.041', currency='USD', basis='fake'),
                      dict(amount=0.04, currency='USD', basis='fake')):
            with self.subTest(bound=bound):
                self.provider.bound = bound
                self.assertEqual('blocked', self.cli('请规划回复').status)
        self.assertEqual([], self.provider.calls)
        self.assertEqual([], self.provider.preflights)
        self.assertEqual([], self.rows())

    def test_personal_budget_does_not_replace_personal_model_access(self):
        ScopeStore(self.db).select(self.user, None)
        budget = self.budget()
        self.assertEqual('blocked', self.cli('请提供介绍文案').status)
        self.assertEqual([], self.provider.calls)
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.client)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))
        self.assertEqual('completed', self.phone('请提供介绍文案')['status'])
        self.assertEqual(2, len(self.provider.calls))
        for row in self.rows():
            self.assertEqual(budget, row['user_budget_id'])
            self.assertIsNone(row['project_budget_id'])
            self.assertIsNone(row['project_id'])

    def test_budget_grant_revocation_preserves_spend(self):
        user_budget, _ = self.fund()
        self.provider.choice = 'CLARIFY'
        self.cli('请问还缺哪项资料')
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id="
                        '(SELECT authorization_ref FROM conversation_model_budgets WHERE budget_id=?)', (user_budget,))
        self.assertEqual('blocked', self.phone('请写一份回复')['status'])
        self.assertEqual(1, len(self.provider.calls))
        self.assertEqual('0.02', self.rows()[0]['actual_cost'])
        with self.assertRaisesRegex(ValueError, 'overlaps'):
            self.budget()

    def verify_revocation(self, *, during):
        self.fund()
        for channel in ('cli', 'wecom'):
            with self.subTest(channel=channel, during=during):
                self.grant_project(self.user, self.project.project_id)
                ask = (lambda t: self.cli(t).status) if channel == 'cli' else (lambda t: self.phone(t)['status'])
                self.provider.before_complete = lambda: None
                self.assertEqual('completed', ask('作为上下文的第一句话'))
                session = self.consent(channel)
                previous_calls = len(self.provider.calls)
                if during == 'before_planner':
                    self.revoke()
                    expected = 0
                elif during == 'in_planner':
                    self.provider.before_complete = self.revoke
                    expected = 1
                else:
                    original = LLMPlanner.respond
                    def before_answer(planner, context):
                        self.revoke()
                        return original(planner, context)
                    expected = 1
                if during == 'before_answer':
                    with patch.object(LLMPlanner, 'respond', before_answer):
                        self.assertEqual('blocked', ask('请继续整理这份文案'))
                else:
                    self.assertEqual('blocked', ask('请继续整理这份文案'))
                self.assertEqual(previous_calls + expected, len(self.provider.calls))
                self.assertTrue(ConversationAccess(self.db).active(
                    self.user, session, self.project.project_id, self.client))
                self.assertFalse(ScopeStore(self.db).model_access_active(
                    self.user, self.project.project_id, project_model_identity(self.client)))

    def test_parent_revoke_before_planner_on_both_channels(self):
        self.verify_revocation(during='before_planner')

    def test_parent_revoke_during_planner_on_both_channels(self):
        self.verify_revocation(during='in_planner')

    def test_parent_revoke_before_answer_on_both_channels(self):
        self.verify_revocation(during='before_answer')

    def test_revocation_during_preflight_does_not_dispatch(self):
        self.fund()
        self.provider.preflight = self.revoke
        self.assertEqual('blocked', self.cli('请整理文案').status)
        self.assertEqual([], self.provider.calls)
        row, = self.rows()
        self.assertEqual(('unknown', 'dispatch_failed', None),
                         (row['status'], row['outcome'], row['dispatched_at']))

    def verify_receipt(self, status, outcome, cost, *, before=None, currency='USD', output=None):
        self.fund()
        self.provider.cost, self.provider.currency, self.provider.output = cost, currency, output
        if before is not None:
            self.provider.before_complete = before
        self.provider.choice = 'CLARIFY'
        self.cli('请明确目标')
        row, = self.rows()
        self.assertEqual(1, len(self.provider.calls))
        self.assertEqual((status, outcome, cost if status == 'known' else None),
                         (row['status'], row['outcome'], row['actual_cost']))
        return row

    def test_unknown_fee_and_wrong_currency_are_not_refunded(self):
        row = self.verify_receipt('unknown', 'completed', '0.02', currency='CNY')
        self.assertEqual('0.04', row['reserved_amount'])
        self.assertEqual('blocked', self.phone('再请明确目标')['status'])
        self.assertEqual(1, len(self.provider.calls))

    def test_missing_fee_blocks_later_calls(self):
        self.verify_receipt('unknown', 'completed', None)
        self.assertEqual('blocked', self.cli('请另做规划').status)
        self.assertEqual(1, len(self.provider.calls))

    def test_overrun_records_cost_then_blocks(self):
        self.verify_receipt('known', 'completed', '0.041')
        self.assertEqual('blocked', self.cli('请另做规划').status)
        self.assertEqual(1, len(self.provider.calls))

    def test_invalid_output_with_known_cost_is_metered(self):
        row = self.verify_receipt('known', 'invalid_output', '0.02', output='{not json}')
        self.assertNotIn('not json', str(dict(row)))
        # A second settlement attempt must not overwrite a billable receipt.
        from runtime.scope.conversation_budget import ConversationBudget
        control = object.__new__(ConversationBudget)
        control.db = self.db
        control.finish_model(row['call_id'], '0', 'USD', datetime.now(timezone.utc), outcome='completed')
        self.assertEqual('0.02', self.rows()[0]['actual_cost'])

    def test_provider_failure_keeps_reservation_and_sensitive_error_out_of_meter(self):
        def fail():
            raise RuntimeError('synthetic secret error')
        row = self.verify_receipt('unknown', 'failed', None, before=fail)
        self.assertNotIn('synthetic secret error', str(dict(row)))
        self.assertEqual('blocked', self.phone('继续规划')['status'])
        self.assertEqual(1, len(self.provider.calls))

    def test_provider_failure_can_settle_a_known_receipt(self):
        def fail():
            error = RuntimeError('synthetic error')
            error.actual_cost, error.currency, error.usage = '0.02', 'USD', {'input_tokens': 4}
            raise error
        row = self.verify_receipt('known', 'failed', '0.02', before=fail)
        self.assertEqual({'input_tokens': 4}, json.loads(row['normalized_usage']))

    def test_timeout_does_not_resettle_or_replay_late_provider_reply(self):
        self.client = replace(self.client, timeout=0.1)
        self.gateway = self.runtime.gateway(self.db, (self.cli_adapter,), user_ref=self.user)
        release, finished = threading.Event(), threading.Event()
        def wait():
            release.wait(5)
            finished.set()
        self.provider.before_complete = wait
        self.fund()
        try:
            self.assertEqual('blocked', self.cli('请规划回复', message_id='timeout-budget').status)
            row, = self.rows()
            self.assertEqual(('unknown', 'timeout'), (row['status'], row['outcome']))
            self.assertEqual('blocked', self.cli('请规划回复', message_id='timeout-budget').status)
            self.assertEqual('blocked', self.phone('请规划新回复')['status'])
        finally:
            release.set()
        self.assertTrue(finished.wait(3))
        self.assertEqual(1, len(self.provider.calls))
        self.assertEqual('unknown', self.rows()[0]['status'])

    def test_same_authorizations_yield_same_decisions_and_charges_through_cli_and_wecom(self):
        self.fund()
        # Bind an existing read-only tool, its own synthetic Grant, and a fake transport.
        fixture = tools.HarnessTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        grant = dict(fixture.db.execute("SELECT * FROM automation_grants WHERE grant_id='grant'").fetchone())
        grant['user_ref'] = self.user
        self.db.execute(f"INSERT INTO automation_grants ({','.join(grant)}) VALUES ({','.join('?' for _ in grant)})",
                        tuple(grant.values()))
        def bind_research(db):
            research = tools.AIResearchCapability(tools.Repository(db),
                tools.ResearchConnection(self.user, 'grant', 'Asia/Shanghai'), fixture.public, clock=lambda: tools.NOW)
            return {'ai_research': research}
        self.capabilities = bind_research
        for choice, text, status, count, expected in (
                ('DIRECT', '帮我编写一份每周学习计划文案', 'completed', 2, '本地回复'),
                ('ai_research.search', '请查今天AI的更新并整理重点', 'completed', 2, '已有授权工具'),
                ('CODEX', '按验收目标落实这项工作', 'waiting_input', 1, '执行预览'),
                ('CLARIFY', '我还有一些细节未提供', 'waiting_input', 1, '待补充验收标准'),
                ('BLOCKED', '请判断是否能继续这件事', 'blocked', 1, '待补充验收标准')):
            with self.subTest(choice=choice):
                self.provider.choice = choice
                # Real foreground CLI adapter; it owns and closes its own runtime at EOF.
                before = len(self.provider.calls)
                outputs = []
                with ChannelOrchestrationRuntime(self.path, background.ControlledExecutor(), self.agent, self.fixture.plan) as runtime:
                    run_session(runtime, self.db, self.user, 'terminal', read_line=iter([text]).__next__, write=outputs.append)
                self.assertIn(expected, outputs[0])
                self.assertEqual(count, len(self.provider.calls) - before)
                cli_meter = self.rows()[-count:]
                before = len(self.provider.calls)
                response = self.phone(text)
                self.assertEqual(status, response['status'])
                self.assertIn(expected, response['text'])
                self.assertEqual(count, len(self.provider.calls) - before)
                phone_meter = self.rows()[-count:]
                for cli_call, phone_call in zip(cli_meter, phone_meter):
                    self.assertNotEqual(cli_call['turn_id'], phone_call['turn_id'])
                    self.assertNotEqual(cli_call['session_id'], phone_call['session_id'])
                    fields = ('user_budget_id', 'project_budget_id', 'call_ordinal', 'call_stage', 'actual_cost')
                    self.assertEqual(tuple(cli_call[k] for k in fields), tuple(phone_call[k] for k in fields))
        self.assertEqual(4, len(fixture.public.calls))
        self.assertEqual([], self.executor.calls)
        self.assertEqual(2, self.db.execute("SELECT count(*) FROM natural_control_approvals WHERE status='pending'").fetchone()[0])

    def test_codex_approval_still_required_and_confirmed_only_once(self):
        self.fund()
        starts = []
        run = self.executor.run
        def track_start(*args, **kwargs):
            starts.append(True)
            return run(*args, **kwargs)
        self.executor.run = track_start
        self.provider.choice = 'CODEX'
        preview = self.phone('请落实当前待办')
        self.assertIn('执行预览', preview['text'])
        self.assertEqual('pending', self.fixture.approval('wecom')['status'])
        self.assertEqual([], starts)
        submitted = self.phone('确认', message_id='fake-approval-once')
        self.assertIn('后台', submitted['text'])
        self.assertTrue(self.executor.entered.wait(5))
        self.phone('确认', message_id='fake-approval-once')
        self.phone('确认', message_id='fake-approval-new-message')
        self.assertEqual([True], starts)
        self.assertEqual(1, len(self.provider.calls))
        self.assertEqual(1, self.db.execute('SELECT count(*) FROM codex_executions').fetchone()[0])
        self.executor.release.set()
        self.fixture.assert_intact()

    def test_interleaved_turns_keep_their_own_history_authorization(self):
        self.fund()
        marker = '我喜欢合成的岩茶'
        self.cli('开始本地问答', conversation='outer')
        self.consent('cli', conversation='outer')
        self.cli(marker, conversation='outer')
        outer, inner = '请整理我的茶饮偏好', '请整理普通说明'
        propose = LLMPlanner.propose

        def interleave(planner, context):
            candidate = propose(planner, context)
            if context.current_user_message == outer:
                self.assertEqual('completed', self.cli(inner, conversation='inner').status)
            return candidate

        before = len(self.provider.calls)
        with patch.object(LLMPlanner, 'propose', interleave):
            self.assertEqual('completed', self.cli(outer, conversation='outer').status)
        prompts = [prompt for _, prompt in self.provider.calls[before:]]
        self.assertEqual([outer, inner, inner, outer], [p['current_user_message'] for p in prompts])
        self.assertEqual([[], []], [p['session_context'] for p in prompts[1:3]])
        for prompt in (prompts[0], prompts[3]):
            self.assertIn(marker, [turn['text'] for turn in prompt['session_context']])

    def test_history_is_partitioned_by_project_user_and_session(self):
        scope = ScopeStore(self.db)
        self.fund()
        marker = '之前说明临时甲的偏好是乌龙茶'
        self.assertEqual('completed', self.cli('开始本地问答').status)
        original_session = self.consent('cli', conversation='owner')
        self.assertTrue(ConversationAccess(self.db).active(self.user, original_session, self.project.project_id, self.client))
        self.assertEqual('completed', self.cli(marker).status)
        self.assertEqual('completed', self.cli('我偏好哪种茶？').status)
        self.assertIn(marker, str(self.provider.calls[-2][1]['session_context']))
        self.cli('在另一个会话中开始', conversation='another')
        self.assertNotIn(marker, str(self.provider.calls[-2][1]['session_context']))
        second = scope.create(self.user, '第二个合成项目')
        scope.select(self.user, second.project_id)
        self.grant_project(self.user, second.project_id)
        self.budget(second.project_id)
        self.cli('请从不同项目开始')
        self.assertNotIn(marker, str(self.provider.calls[-2][1]['session_context']))
        other = 'separate-fake-owner'
        third = scope.create(other, '另一用户的合成项目')
        scope.select(other, third.project_id)
        self.grant_project(other, third.project_id)
        self.budget(user=other)
        self.budget(third.project_id, user=other)
        with ChannelOrchestrationRuntime(self.path, background.ControlledExecutor(),
                lambda db: self.agent(db, other), self.fixture.plan) as runtime:
            output = []
            run_session(runtime, self.db, other, 'other-channel-user',
                        read_line=iter(['请帮另一个用户规划工作']).__next__, write=output.append)
            self.assertIn('本地回复', output[0])
        self.assertNotIn(marker, str(self.provider.calls[-2][1]['session_context']))
        self.assertEqual(other, self.rows()[-1]['user_id'])
        scope.select(self.user, self.project.project_id)
        self.assertTrue(ConversationAccess(self.db).active(self.user, original_session, self.project.project_id, self.client))
        self.revoke()
        count = len(self.provider.calls)
        self.assertEqual('blocked', self.cli('尝试获取之前的项目历史').status)
        self.assertEqual(count, len(self.provider.calls))

    def test_concurrent_last_call_and_replay_use_independent_connections(self):
        self.fund(user_calls=1, project_calls=1)
        self.provider.choice = 'CLARIFY'
        first_entered, release = threading.Event(), threading.Event()
        def hold():
            first_entered.set()
            release.wait(5)
        self.provider.before_complete = hold
        def request(mid):
            with closing(connect(self.path)) as db:
                gateway = self.runtime.gateway(db, (self.cli_adapter,), user_ref=self.user)
                payload = dict(sender_ref='owner', conversation_ref='owner', text='请说明需要哪些材料',
                    message_id=mid, received_at=datetime.now(timezone.utc).isoformat())
                return gateway.receive('cli', payload).status
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(request, 'same-thread-call')
            try:
                self.assertTrue(first_entered.wait(3))
                self.assertEqual('processing', pool.submit(request, 'same-thread-call').result(3))
                self.assertEqual('blocked', pool.submit(request, 'competing-call').result(3))
                self.assertEqual(1, len(self.provider.calls))
                self.assertEqual('reserved', self.rows()[0]['status'])
            finally:
                release.set()
            self.assertEqual('waiting_input', first.result(3))
        self.assertEqual('blocked', request('after-settlement'))
        self.assertEqual('waiting_input', request('same-thread-call'))
        self.assertEqual(1, len(self.rows()))
        self.assertEqual(1, len(self.provider.calls))

    def test_sqlite_busy_admission_is_closed(self):
        self.fund()
        self.db.execute('PRAGMA busy_timeout=20')
        with closing(connect(self.path)) as writer:
            def hold_lock(*args, **kwargs):
                writer.execute('BEGIN IMMEDIATE')
                return self.provider.bound
            self.provider.cost_bound = hold_lock
            from runtime.scope.conversation_budget import ConversationBudget
            reserve = ConversationBudget.reserve_model
            def contend(control, *args):
                try:
                    return reserve(control, *args)
                except LLMClientError as exc:
                    self.assertIsInstance(exc.__context__, sqlite3.OperationalError)
                    self.assertEqual(sqlite3.SQLITE_BUSY, exc.__context__.sqlite_errorcode)
                    raise
                finally:
                    writer.rollback()
            with patch.object(ConversationBudget, 'reserve_model', contend):
                self.assertEqual('blocked', self.cli('请规划一下').status)
        self.assertEqual([], self.provider.preflights)
        self.assertEqual([], self.provider.calls)
        self.assertEqual([], self.rows())

    def test_abrupt_host_exit_preserves_reservation_and_prevents_replay(self):
        self.fund()
        marker = Path(self.path).with_name('budget-crash-entry.json')
        runner = os.environ['STEPHEN_BUDGET_TEST_RUNNER']
        argv = [sys.executable, '-B', '-I', '-X', 'utf8', runner, '--budget-crash-child',
                self.path, str(marker), self.user]
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                stdout, stderr = child.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate(timeout=5)
                raise
            exit_time = utc_text(datetime.now(timezone.utc))
            self.assertEqual(73, child.returncode, (stdout, stderr))
            entry = json.loads(marker.read_text(encoding='utf-8'))
            self.assertEqual((child.pid, 1), (entry['pid'], entry['calls']))
        with closing(connect(self.path)) as db, ChannelOrchestrationRuntime(
                self.path, background.ControlledExecutor(), self.agent, self.fixture.plan) as recovery:
            row, = self.rows(db)
            self.assertEqual('reserved', row['status'])
            self.assertIsNone(row['actual_cost'])
            self.assertIsNone(row['settled_at'])
            self.assertTrue(row['dispatched_at'])
            msg = db.execute('SELECT status FROM conversation_messages WHERE message_id=?',
                             (CRASH_MESSAGE['message_id'],)).fetchone()
            self.assertEqual('processing', msg[0])
            reopened = recovery.gateway(db, (self.cli_adapter,), user_ref=self.user)
            original = dict(CRASH_MESSAGE, received_at=datetime.now(timezone.utc).isoformat())
            self.assertEqual('processing', reopened.receive('cli', original).status)
            fresh = dict(original, message_id='budget-crash-recovery-fresh')
            self.assertEqual('blocked', reopened.receive('cli', fresh).status)
            self.assertEqual([], self.provider.calls)
            self.assertEqual([], self.provider.preflights)
            self.assertEqual([dict(row)], [dict(r) for r in self.rows(db)])
            self.assertFalse(db.execute('SELECT 1 FROM codex_executions').fetchone())
        self.fixture.assert_intact()
        print('BUDGET_CRASH_EVIDENCE ' + json.dumps(dict(argv=argv, child=entry, exit_code=73,
              observed_exit_at=exit_time, original_message_status='processing', fresh_message_status='blocked',
              reservation_status=row['status'], dispatched_at=row['dispatched_at'], call_id=row['call_id'],
              reserved_amount=row['reserved_amount'], actual_cost=row['actual_cost'], recovery_provider_calls=0)))

    def test_unbound_client_cannot_enter_preflight(self):
        client = replace(self.client, conversation_budget_required=True)
        with self.assertRaisesRegex(LLMClientError, 'bound conversation'):
            client.complete_plan({'current_user_message': 'bounded'})
        self.assertEqual([], self.provider.preflights)
        self.assertEqual([], self.provider.calls)

    def test_0058_upgrade_preserves_existing_schema_and_rows(self):
        db_path = Path(self.path).with_name('upgrade.sqlite3')
        with closing(connect(db_path)) as db:
            files = [file for file in connection._files() if file.name[:4] <= '0060']
            self.assertTrue(files[-3].name.startswith('0058_'))
            with patch.object(connection, '_files', return_value=files[:-2]):
                connection.init_db(db)
            historical_project = ScopeStore(db).create('synthetic', 'pre-migration sentinel')
            objects = lambda: set(map(tuple, db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master')))
            before = objects()
            before_checksums = list(map(tuple, db.execute('SELECT * FROM schema_migrations ORDER BY version')))
            with patch.object(connection, '_files', return_value=files):
                connection.init_db(db)
            after = objects()
            self.assertEqual({(kind, name, table) for kind, name, table, sql in before},
                             {(kind, name, table) for kind, name, table, sql in after
                              if (kind, name, table) in {(x[0], x[1], x[2]) for x in before}})
            self.assertEqual({'conversation_model_budgets', 'conversation_model_calls', 'conversation_canary_batches'},
                {name for kind,name,table,sql in after-before if kind == 'table'})
            checksums = list(map(tuple, db.execute('SELECT * FROM schema_migrations ORDER BY version')))
            self.assertEqual(before_checksums, checksums[:-2])
            self.assertEqual('0059_conversation_model_budgets', checksums[-2][0])
            self.assertEqual('0060_conversation_canary_batches', checksums[-1][0])
            self.assertEqual((historical_project,), ScopeStore(db).projects('synthetic'))
            self.assertEqual('ok', db.execute('PRAGMA integrity_check').fetchone()[0])
            self.assertEqual([], db.execute('PRAGMA foreign_key_check').fetchall())
            for table in ('conversation_model_budgets', 'conversation_model_calls', 'conversation_canary_batches'):
                self.assertEqual(0, db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
            with patch.object(connection, '_files', return_value=files):
                connection.init_db(db)
            self.assertEqual(after, objects())
            self.assertTrue(db_path.with_name(db_path.name + '.pre-0060_conversation_canary_batches.bak').is_file())
