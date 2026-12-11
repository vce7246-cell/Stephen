"""Subscription canary exercises the real CLI without an external proxy or credentials."""
import io
import json
import os
import sqlite3
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from runtime.cli import __main__ as cli
from runtime.core.clock import utc_text
from runtime.database import connection
from runtime.scope import conversation_budget as budget
from runtime.scope.responder import project_model_identity
from runtime.scope.store import ScopeStore

SID = 'S-1-5-21-100-200-300-2001'


class SubscriptionCliTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=os.environ['STEPHEN_TEST_TEMP'])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project_root = self.root / 'project'
        self.project_root.mkdir()
        (self.project_root / 'README.md').write_text('Synthetic project.', encoding='utf-8')
        self.project_bytes = {p.name: p.read_bytes() for p in self.project_root.iterdir()}
        self.addCleanup(lambda: self.assertEqual(self.project_bytes,
            {p.name: p.read_bytes() for p in self.project_root.iterdir()}))
        self.path = self.root / 'fixture.sqlite'
        self.binding = self.root / 'binding.json'
        self.user = 'subscription-synthetic-owner'
        self.binding.write_text(json.dumps(dict(windows_sid=SID, user_ref=self.user)), encoding='utf-8')
        self.db = connection.connect(self.path)
        self.addCleanup(self.db.close)
        connection.init_db(self.db)
        self.scope = ScopeStore(self.db)
        self.project = self.scope.create(self.user, 'Subscription fixture').project_id
        self.scope.select(self.user, self.project)
        self.now = datetime.now(timezone.utc)
        self.starts, self.expires = self.now-timedelta(minutes=1), self.now+timedelta(minutes=10)

    def grant(self, workflow, terms):
        ref = uuid4().hex
        start, end = utc_text(self.starts), utc_text(self.expires)
        self.db.execute("INSERT INTO automation_grants (grant_id,workflow_id,user_ref,scope_json,"
                        "notification_scope_json,timezone,status,valid_from_at,expires_at,confirmed_at,created_at,updated_at) "
                        "VALUES (?,?,?,?,'{}','UTC','active',?,?,?,?,?)",
                        (ref, workflow, self.user, json.dumps(terms), start, end, start, start, start))
        return ref

    def fund(self, *, subscription, max_calls=5, user_calls=9, project_calls=9, legacy=False):
        from runtime.cli import mock_runtime
        provider = mock_runtime.SubscriptionMockProvider(choice=None) if subscription else mock_runtime.LocalMockProvider()
        provider_id = 'local-proxy' if subscription else 'mock'
        self.identity = identity = project_model_identity(mock_runtime.LocalMockClient(
            provider, provider_id=provider_id, model_id=provider.model))
        code = self.scope.preview_model_access(self.user, self.project, identity)
        self.assertTrue(self.scope.confirm_model_access(self.user, self.project, identity, code))
        terms = dict(exact_model_identity=identity, starts_at=utc_text(self.starts),
                     expires_at=utc_text(self.expires), max_calls=max_calls)
        kind = {'metering_kind': 'subscription_calls'} if subscription else {}
        price = dict(max_per_call_amount=None, currency=None) if subscription else dict(max_per_call_amount='0.02', currency='USD')
        def historical_row(table, row):
            self.db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                            tuple(row.values()))
        funds = []
        for project in (None, self.project):
            limits = dict(terms, **price, **kind, max_calls=project_calls if project else user_calls,
                          scope_type='project' if project else 'user',
                          project_id=project, max_window_amount=None if subscription else '1', version=1)
            authorization = self.grant(budget.BUDGET_GRANT, limits)
            if legacy:
                stamp = utc_text(self.now)
                funds.append(uuid4().hex)
                historical_row('conversation_model_budgets', dict(limits, budget_id=funds[-1],
                    user_id=self.user, authorization_ref=authorization, status='active', created_at=stamp, updated_at=stamp))
            else:
                funds.append(budget.activate_budget(self.db, authorization, self.now))
        batch_terms = dict(terms, **price, **kind, project_id=self.project,
                           max_total_amount=None if subscription else '1')
        self.batch_grant = self.grant(budget.SUBSCRIPTION_BATCH_GRANT, batch_terms) if subscription else 'fixture'
        if legacy:
            self.batch = uuid4().hex
            historical_row('conversation_canary_batches', dict(batch_terms, batch_id=self.batch,
                user_id=self.user, authorization_ref=self.batch_grant, status='active', created_at=stamp, updated_at=stamp))
            session = uuid4().hex
            self.db.execute('INSERT INTO harness_sessions VALUES (?,?,?)', (session, self.user, stamp))
            historical_row('conversation_model_calls', dict(call_id=uuid4().hex, user_budget_id=funds[0],
                project_budget_id=funds[1], user_id=self.user, project_id=self.project, session_id=session,
                turn_id=uuid4().hex, call_ordinal=1, call_stage='planner', exact_model_identity=identity,
                reserved_amount='0.01', actual_cost='0.01', currency='USD', status='known', outcome='completed',
                normalized_usage='{"total_tokens":20}', created_at=stamp, reserved_at=stamp, dispatched_at=stamp,
                settled_at=stamp, canary_batch_id=self.batch))
            return funds
        self.batch = budget.create_canary_batch(self.db, user_id=self.user, project_id=self.project,
            exact_model_identity=identity, starts_at=self.starts, expires_at=self.expires,
            max_calls=max_calls, **price, **kind, max_total_amount=batch_terms['max_total_amount'],
            authorization_ref=self.batch_grant)
        return funds

    def argv(self, *, subscription=True):
        args = ['--db', str(self.path), '--binding', str(self.binding), '--interactive', '--mock',
                '--mock-batch-id', self.batch]
        return args + (['--mock-subscription'] if subscription else [])

    def project_env(self):
        return {'STEPHEN_PROJECT_ROOTS': json.dumps({self.project: str(self.project_root)})}

    def run_cli(self, *turns, subscription=True):
        output, errors = io.StringIO(), io.StringIO()
        with (patch.object(cli, 'windows_sid', return_value=SID),
              patch('sys.stdin', io.StringIO('\n'.join(turns)+'\n')),
              patch.dict(os.environ, self.project_env()),
              redirect_stdout(output), redirect_stderr(errors)):
            try:
                code = cli.main(self.argv(subscription=subscription))
            except SystemExit as err:
                code = err.code
        return code, output.getvalue(), errors.getvalue()

    def calls(self):
        return [dict(row) for row in self.db.execute('SELECT * FROM conversation_model_calls ORDER BY rowid')]

    def test_subscription_cli_five_calls_survive_restart(self):
        from runtime.cli.mock_runtime import SubscriptionMockProvider
        self.fund(subscription=True)
        wire = []
        original = SubscriptionMockProvider._fake_upstream
        def observe(provider, path, body):
            wire.append((path, json.loads(body)))
            return original(provider, path, body)
        with patch.object(SubscriptionMockProvider, '_fake_upstream', observe):
            for prompts in (('你好，一', '你好，二'), ('请先澄清第三条',), ('第六次必须拒绝',)):
                code, output, errors = self.run_cli(*prompts)
                self.assertEqual(0, code, errors)
                self.assertIn('LOCAL MOCK', output)
        rows = self.calls()
        self.assertEqual(['planner','answer','planner','answer','planner'], [r['call_stage'] for r in rows])
        self.assertEqual(5, len(wire))
        self.assertTrue(all(p == '/v1/chat/completions' and 'max_tokens' not in body
                            and 'max_completion_tokens' not in body for p, body in wire))
        for row in rows:
            self.assertEqual(('subscription_calls','known',None,None,None), tuple(row[k] for k in
                ('metering_kind','status','reserved_amount','actual_cost','currency')))
            self.assertIsNotNone(row['dispatched_at'])
            usage = json.loads(row['normalized_usage'])
            self.assertEqual((12, 6, 18, 2, 1), (usage['prompt_tokens'], usage['completion_tokens'],
                usage['total_tokens'], usage['prompt_tokens_details']['cached_tokens'],
                usage['completion_tokens_details']['reasoning_tokens']))
        self.assertFalse(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def test_missing_usage_unknown_occupies_slot_no_replay(self):
        from runtime.cli.mock_runtime import SubscriptionMockProvider
        self.fund(subscription=True)
        wire = []
        original = SubscriptionMockProvider._fake_upstream
        def missing(provider, path, body):
            wire.append(path)
            reply = original(provider, path, body)
            del reply['usage']
            return reply
        with patch.object(SubscriptionMockProvider, '_fake_upstream', missing):
            self.assertEqual(0, self.run_cli('第一次没有 Usage')[0])
            self.assertEqual(0, self.run_cli('恢复后不得重放')[0])
        self.assertEqual(['/v1/chat/completions'], wire)
        row, = self.calls()
        self.assertEqual(('unknown',None,None), (row['status'],row['actual_cost'],row['normalized_usage']))
        self.assertIsNotNone(row['dispatched_at'])

    def test_count_grant_revoked_and_real_entry_fail_closed(self):
        from runtime.cli.mock_runtime import SubscriptionMockProvider
        self.fund(subscription=True)
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?", (self.batch_grant,))
        with patch.object(SubscriptionMockProvider, '_fake_upstream') as upstream:
            self.assertEqual(0, self.run_cli('此批次已撤权')[0])
            args = [arg for arg in self.argv() if arg != '--mock']
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                cli.main(args)
            self.assertEqual(2, caught.exception.code)
            upstream.assert_not_called()
        self.assertEqual([], self.calls())

    def test_user_limit_denies_answer(self):
        self.fund(subscription=True, user_calls=1)
        code, output, errors = self.run_cli('用户额度只够 Planner')
        self.assertEqual(0, code, errors)
        self.assertIn('对话预算不允许继续', output)
        row, = self.calls()
        self.assertEqual(('planner', 'known'), (row['call_stage'], row['status']))

    def test_project_limit_denies_answer(self):
        self.fund(subscription=True, project_calls=1)
        code, output, errors = self.run_cli('项目额度只够 Planner')
        self.assertEqual(0, code, errors)
        self.assertIn('对话预算不允许继续', output)
        row, = self.calls()
        self.assertEqual(('planner', 'known'), (row['call_stage'], row['status']))

    def test_grant_cannot_open_second_subscription_batch(self):
        self.fund(subscription=True)
        with self.assertRaises(sqlite3.IntegrityError):
            budget.create_canary_batch(self.db, user_id=self.user, project_id=self.project,
                exact_model_identity=self.identity, starts_at=self.starts, expires_at=self.expires,
                max_calls=5, max_per_call_amount=None, max_total_amount=None, currency=None,
                authorization_ref=self.batch_grant, metering_kind=budget.SUBSCRIPTION_CALLS)
        self.assertEqual(1, self.db.execute('SELECT count(*) FROM conversation_canary_batches').fetchone()[0])

    def test_gmail_migration_preserves_cli_subscription_and_unknown(self):
        from runtime.cli.mock_runtime import SubscriptionMockProvider

        from tests.runtime.historical_schema import migrations_through

        self.db.close()
        self.path = self.root / 'subscription-upgrade.sqlite'
        self.db = connection.connect(self.path)
        self.addCleanup(self.db.close)
        with migrations_through('0061'):
            connection.init_db(self.db)
            self.scope = ScopeStore(self.db)
            self.project = self.scope.create(self.user, 'Historical subscription fixture').project_id
            self.scope.select(self.user, self.project)
            self.fund(subscription=True)
            self.assertEqual(0, self.run_cli('保留成功用量')[0])
            original = SubscriptionMockProvider._fake_upstream

            def without_usage(provider, path, body):
                reply = original(provider, path, body)
                del reply['usage']
                return reply

            with patch.object(SubscriptionMockProvider, '_fake_upstream', without_usage):
                self.assertEqual(0, self.run_cli('保留不能核实的调用')[0])
        tables = ('conversation_model_budgets', 'conversation_canary_batches', 'conversation_model_calls',
                  'automation_grants', 'schema_migrations')
        def snapshot(table):
            return [tuple(row) for row in self.db.execute(f'SELECT * FROM {table} ORDER BY rowid')]

        before = {table: snapshot(table) for table in tables}
        self.assertEqual(['known', 'known', 'unknown'], [row['status'] for row in self.calls()])
        connection.init_db(self.db)
        connection.require_schema(self.db)
        for table in tables[:-1]:
            self.assertEqual(before[table], snapshot(table))
        self.assertEqual(before['schema_migrations'], snapshot('schema_migrations')[:len(before['schema_migrations'])])
        self.assertIn('0062_personal_gmail_subscription_metering', {r[0] for r in snapshot('schema_migrations')})
        with patch.object(SubscriptionMockProvider, '_fake_upstream') as upstream:
            self.assertEqual(0, self.run_cli('旧调用仍不得重放')[0])
            upstream.assert_not_called()
        self.assertEqual(before['conversation_model_calls'], snapshot('conversation_model_calls'))

    def test_upgrade_preserves_funded_money_and_historical_calls(self):
        from tests.runtime.historical_schema import migrations_through

        self.db.close()
        self.path = self.root / 'upgrade.sqlite'
        self.db = connection.connect(self.path)
        self.addCleanup(self.db.close)
        with migrations_through('0060'):
            connection.init_db(self.db)
            self.scope = ScopeStore(self.db)
            self.project = self.scope.create(self.user, 'Historical money fixture').project_id
            self.scope.select(self.user, self.project)
            self.fund(subscription=False, legacy=True)
            before_migrations = list(map(tuple, self.db.execute('SELECT * FROM schema_migrations ORDER BY version')))
        tables = ('conversation_model_budgets', 'conversation_canary_batches', 'conversation_model_calls')
        before = {t:[dict(row) for row in self.db.execute(f'SELECT * FROM {t} ORDER BY rowid')] for t in tables}
        self.assertTrue(before['conversation_model_calls'])
        connection.init_db(self.db)
        for t in tables:
            after = [dict(row) for row in self.db.execute(f'SELECT * FROM {t} ORDER BY rowid')]
            self.assertEqual(['money']*len(after), [r.pop('metering_kind') for r in after])
            self.assertEqual(before[t], after)
        migrations = list(map(tuple, self.db.execute('SELECT * FROM schema_migrations ORDER BY version')))
        self.assertEqual(before_migrations, migrations[:len(before_migrations)])
        self.assertEqual('0061_subscription_call_metering', migrations[len(before_migrations)][0])
        self.assertEqual([], self.db.execute('PRAGMA foreign_key_check').fetchall())
        self.assertEqual(1, self.db.execute('PRAGMA foreign_keys').fetchone()[0])
        self.assertEqual('ok', self.db.execute('PRAGMA integrity_check').fetchone()[0])
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE conversation_model_budgets SET max_calls=max_calls+1")
        code, _, errors = self.run_cli('既有金额预算', subscription=False)
        self.assertEqual(0, code, errors)
        rows = self.calls()
        self.assertGreater(len(rows), 1)
        self.assertTrue(all((r['metering_kind'], r['status'], r['actual_cost'], r['currency']) ==
                            ('money', 'known', '0.01', 'USD') for r in rows))

