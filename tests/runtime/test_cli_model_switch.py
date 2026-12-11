"""The actual CLI, one temporary session, and isolated provider replies."""
import asyncio
import io
import json
import os
from pathlib import Path
from datetime import timedelta
from decimal import Decimal
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib import request
from urllib.error import HTTPError
from uuid import uuid4

from runtime.cli import __main__ as cli, tui
from runtime.cli.deepseek_tokenizer import VERSION
from runtime.cli.model_switch import create_deepseek_client
from runtime.credentials import import_deepseek, import_local_proxy
from runtime.credentials.broker import MockCredentialBroker
from runtime.credentials.deepseek import ENDPOINT, MODEL, MODEL_GRANT
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.model_transport import model_resource
from runtime.core.clock import utc_text
from runtime.scope import conversation_budget as budget
from runtime.scope.responder import project_model_identity
from runtime.harness import deepseek_pricing
from tests.runtime import test_proxy_cli_standalone as standalone_proxy
from tests.runtime import test_proxy_cli_wiring as proxy
from tests.runtime import test_subscription_cli as fixtures
from tests.runtime.test_phase2_5a4_local_remediation import fixture_settings
from tests.runtime.test_primary_model_route import FixtureTokenizer

try:
    from prompt_toolkit import layout
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
except ImportError:
    create_pipe_input = None


class CliModelSwitchTests(TestCase):
    setUp = fixtures.SubscriptionCliTests.setUp
    grant = fixtures.SubscriptionCliTests.grant
    project_env = fixtures.SubscriptionCliTests.project_env
    calls = fixtures.SubscriptionCliTests.calls
    start_upstream = proxy.ProxyCliTests.start_upstream
    fund_proxy = proxy.ProxyCliTests.fund_proxy

    def enroll_deepseek(self):
        self.deepseek_store = self.root / 'deepseek-store'
        out, err = io.StringIO(), io.StringIO()
        argv = ['--db', str(self.path), '--binding', str(self.binding), '--account-ref', 'ds-account',
                '--deepseek-secret-store', str(self.deepseek_store), '--expires-at', self.expires.isoformat()]
        before = self.db.execute('SELECT count(*) FROM automation_grants').fetchone()[0]
        with (patch.object(import_local_proxy, 'windows_sid', return_value=fixtures.SID),
              patch.object(import_deepseek, '_read_secret', return_value='SYNTHETIC_DEEPSEEK') as prompt,
              redirect_stdout(out), redirect_stderr(err)):
            self.assertEqual(0, import_deepseek.main(argv), err.getvalue())
        prompt.assert_called_once()
        self.assertNotIn('SYNTHETIC_DEEPSEEK', out.getvalue())
        self.assertEqual(before, self.db.execute('SELECT count(*) FROM automation_grants').fetchone()[0])
        receipt = json.loads(out.getvalue())
        cipher, = self.deepseek_store.glob('*.dpapi')
        self.assertNotIn(b'SYNTHETIC_DEEPSEEK', cipher.read_bytes())
        self.assertEqual((ENDPOINT, MODEL, MODEL_GRANT, False),
                         tuple(receipt[k] for k in ('endpoint', 'model', 'grant_workflow', 'provider_acceptance_verified')))
        terms = {k: receipt[k] for k in ('credential_ref', 'account_ref', 'client_binding_ref',
                 'provider_binding_ref', 'binding_revision', 'required_scopes', 'provider', 'resource_ref')}
        self.deepseek_grant = self.grant(MODEL_GRANT, terms)
        return fixture_settings(CANARY_LOCAL_USER_REF=self.user, CANARY_CREDENTIAL_REF=receipt['credential_ref'],
            CANARY_ACCOUNT_REF=receipt['account_ref'], CANARY_CLIENT_BINDING_REF=receipt['client_binding_ref'],
            CANARY_MODEL_GRANT_REF=self.deepseek_grant, CANARY_TOKENIZER_VERSION=FixtureTokenizer.version)

    def flash_settings(self, settings, stamp, *, day_type=None):
        settings.update(CANARY_PRICE_SOURCE=deepseek_pricing.PRICE_SOURCE,
                        CANARY_INPUT_PRICE_PER_TOKEN='0.0000003', CANARY_OUTPUT_PRICE_PER_TOKEN='0.0000012',
                        CANARY_STARTS_AT=min(self.starts, stamp-timedelta(minutes=1)).isoformat(),
                        CANARY_EXPIRES_AT=max(self.expires, stamp+timedelta(minutes=1)).isoformat(),
                        CANARY_DEEPSEEK_CHINA_DAY_TYPES={stamp.astimezone(deepseek_pricing.BEIJING).date().isoformat(): day_type}
                        if day_type else {})

    def prepare(self, *, authorize=True, standalone=False):
        self.start_upstream()
        self.fund_proxy()
        self.proxy_batch = self.batch
        self.deepseek_calls = []
        self.deepseek_failure = False
        self.deepseek_granted = True
        self.unverified_answer = False
        self.cache_usage = False
        endpoint = 'https://api.deepseek.com/chat/completions'
        model = 'deepseek-flash'
        if standalone:
            settings = self.enroll_deepseek()
            self.flash_clock = self.now.replace(hour=0, minute=10)
            self.flash_settings(settings, self.flash_clock)
            self.deepseek_session = None
        else:
            resource = model_resource(endpoint, model)
            broker = MockCredentialBroker(lambda grant, user, account, bound:
                self.deepseek_granted and (grant, user, account, bound) ==
                ('fixture-deepseek', self.user, 'ds-account', resource))
            metadata = broker.bind_mock(provider='deepseek', local_user_ref=self.user,
                account_ref='ds-account', client_binding_ref='ds-client', provider_binding_ref='openai-chat-completions/v1',
                granted_scopes=('model.complete',), access_expires_at=self.expires)
            settings = fixture_settings(CANARY_LOCAL_USER_REF=self.user, CANARY_CREDENTIAL_REF=metadata.credential_ref,
                CANARY_ACCOUNT_REF='ds-account', CANARY_CLIENT_BINDING_REF='ds-client',
                CANARY_MODEL_GRANT_REF='fixture-deepseek', CANARY_TOKENIZER_VERSION=FixtureTokenizer.version)
            fake_secrets = type('FakeSecrets', (), {'access_token': lambda _, ref, rev: 'SYNTHETIC_DEEPSEEK'})()
            self.deepseek_session = lambda: nullcontext((broker, fake_secrets))
        self.deepseek_config = self.root / 'deepseek.json'
        self.deepseek_config.write_text(json.dumps(settings), encoding='utf-8')
        self.tokenizer = FixtureTokenizer()
        self.deepseek_batch = 'unavailable'
        if authorize:
            identity = project_model_identity(create_deepseek_client(settings, self.user,
                self.deepseek_session or (lambda: None), self.tokenizer, self.root))
            preview, confirm = self.scope.preview_model_access, self.scope.confirm_model_access
            with (patch.object(fixtures, 'project_model_identity', return_value=identity),
                  patch.object(self.scope, 'preview_model_access', side_effect=lambda *a: preview(*a, role='alternate')),
                  patch.object(self.scope, 'confirm_model_access', side_effect=lambda *a: confirm(*a, role='alternate'))):
                fixtures.SubscriptionCliTests.fund(self, subscription=False)
            self.deepseek_batch = self.batch

        build_opener = request.build_opener
        case = self

        class FakeOpener:
            def __init__(self, handlers):
                self.handlers = handlers

            def open(self, outgoing, *, timeout):
                if outgoing.full_url == case.endpoint:
                    return build_opener(*self.handlers).open(outgoing, timeout=timeout)
                case.assertEqual(endpoint, outgoing.full_url)
                case.assertEqual('Bearer SYNTHETIC_DEEPSEEK', outgoing.get_header('Authorization'))
                data = json.loads(outgoing.data)
                case.assertEqual(model, data['model'])
                case.assertEqual({'type': 'json_object'}, data['response_format'])
                case.deepseek_calls.append(data)
                if case.deepseek_failure:
                    raise HTTPError(outgoing.full_url, 429, 'synthetic failure', {}, io.BytesIO())
                planner = 'candidate_capability' in data['messages'][0]['content']
                reply = (dict(goal='回答问题', user_intent='普通问答', candidate_capability='DIRECT') if planner
                         else dict(response='Fake DeepSeek answered.'))
                response = dict(model=model, choices=[dict(message=dict(content=json.dumps(reply)))],
                    usage=dict(prompt_tokens=21, completion_tokens=9, total_tokens=30))
                if standalone:
                    response['created'] = int(case.flash_clock.timestamp())
                    response['usage'].update(prompt_cache_hit_tokens=5, prompt_cache_miss_tokens=16)
                if case.cache_usage:
                    response['usage']['prompt_cache_miss_tokens'] = 17
                if not planner and case.unverified_answer:
                    response.pop('usage')
                return io.BytesIO(json.dumps(response).encode())

        opener = patch.object(request, 'build_opener', side_effect=lambda *handlers: FakeOpener(handlers))
        opener.start()
        self.addCleanup(opener.stop)

    def run_cli(self, turns=(), *, use_tui=False, deepseek=True, exit_code=0):
        argv = ['--db', str(self.path), '--binding', str(self.binding), '--interactive',
                '--proxy-config', str(self.config), '--proxy-batch-id', self.proxy_batch]
        kwargs = {'credential_session': self.session}
        if deepseek:
            argv.extend(['--deepseek-config', str(self.deepseek_config), '--deepseek-batch-id', self.deepseek_batch])
            kwargs['deepseek_tokenizer'] = self.tokenizer
            if self.deepseek_session is None:
                argv.extend(['--deepseek-secret-store', str(self.deepseek_store)])
            else:
                kwargs['deepseek_credential_session'] = self.deepseek_session
        if use_tui:
            argv.append('--tui')
        inp, out, err = io.StringIO('\n'.join(turns)+'\n'), io.StringIO(), io.StringIO()
        with (patch.object(cli, 'windows_sid', return_value=fixtures.SID), patch.dict(os.environ, self.project_env()),
              patch.object(inp, 'isatty', return_value=use_tui), patch.object(out, 'isatty', return_value=use_tui),
              patch('sys.stdin', inp), redirect_stdout(out), redirect_stderr(err),
              patch.object(deepseek_pricing, 'utc_now', return_value=self.flash_clock)
              if hasattr(self, 'flash_clock') else nullcontext()):
            if exit_code:
                with self.assertRaises(SystemExit) as error:
                    cli.main(argv, **kwargs)
                self.assertEqual(exit_code, error.exception.code, err.getvalue())
                return err.getvalue()
            self.assertEqual(0, cli.main(argv, **kwargs), err.getvalue())
        return out.getvalue()

    @skipUnless(os.name == 'nt', 'Windows DPAPI required')
    def test_deepseek_dpapi_cli_uses_existing_money_ledger(self):
        self.prepare(standalone=True)
        output = self.run_cli(['切到 DeepSeek', 'What is a unit test?', '切回 CLIProxyAPI'])
        self.assertIn(f'Stephen | CLIProxyAPI / {self.model}', output)
        self.assertIn('当前渠道：DeepSeek / deepseek-flash', output)
        self.assertIn('本轮 Usage 合计：输入 42 · 输出 18 · 共 60 Token', output)
        self.assertIn('Usage Planner：输入 21 · 输出 9 · 共 30 Token', output)
        self.assertIn('Usage Answer：输入 21 · 输出 9 · 共 30 Token', output)
        self.assertIn('Fake DeepSeek answered.', output)
        self.assertEqual(2, len(self.deepseek_calls))
        self.assertEqual(self.requests, [])
        self.assertEqual([('money', 'known', '0.000007815')] * 2,
                         [(r['metering_kind'], r['status'], r['actual_cost']) for r in self.calls()])

    @skipUnless(os.name == 'nt', 'Windows DPAPI required')
    def test_deepseek_dpapi_cli_refuses_proxy_grant_before_secret_access(self):
        self.prepare(standalone=True)
        self.db.execute("UPDATE automation_grants SET workflow_id='cli-proxy.model.complete' WHERE grant_id=?",
                        (self.deepseek_grant,))
        with patch.object(WindowsDPAPISecretStore, 'has', side_effect=AssertionError('unexpected secret read')):
            error = self.run_cli(['切到 DeepSeek', 'What is a unit test?'], exit_code=2)
        self.assertIn('invalid DeepSeek route, Broker metadata', error)
        self.assertEqual((self.deepseek_calls, self.requests, self.calls()), ([], [], []))

    @skipUnless(os.name == 'nt', 'Windows DPAPI required')
    def test_deepseek_dpapi_cli_invalid_cache_breakdown_stays_unknown(self):
        self.prepare(standalone=True)
        self.cache_usage = True
        output = self.run_cli(['切到 DeepSeek', 'What is a unit test?'])
        self.assertIn('Usage Planner：不可核验', output)
        self.assertIn('本轮 Usage 合计：不可核验', output)
        self.assertNotIn('Fake DeepSeek answered.', output)
        self.assertEqual((len(self.deepseek_calls), len(self.requests)), (1, 0))
        row, = self.calls()
        self.assertEqual((row['call_stage'], row['status'], row['actual_cost']), ('planner', 'unknown', None))

    @skipUnless(os.name == 'nt', 'Windows DPAPI required')
    def test_deepseek_module_preflight_stops_at_missing_tokenizer(self):
        standalone_proxy.StandaloneProxyCliTests.prepare(self)
        settings = self.enroll_deepseek()
        config = self.root / 'deepseek.json'
        config.write_text(json.dumps(settings), encoding='utf-8')
        result, boundaries = standalone_proxy.StandaloneProxyCliTests.cli(self, extra=(
            '--deepseek-config', str(config), '--deepseek-secret-store', str(self.deepseek_store),
            '--deepseek-batch-id', 'not-reached'))
        self.assertEqual(result.returncode, 2)
        self.assertIn('requires an approved tokenizer matching CANARY_TOKENIZER_VERSION', result.stderr)
        self.assertEqual((boundaries, self.calls()), ([], []))

    @skipUnless(os.name == 'nt', 'Windows DPAPI required')
    def test_deepseek_module_rejects_unpinned_tokenizer(self):
        standalone_proxy.StandaloneProxyCliTests.prepare(self)
        settings = self.enroll_deepseek()
        settings['CANARY_TOKENIZER_VERSION'] = VERSION
        config, tokenizer = self.root / 'deepseek.json', self.root / 'tokenizer.json'
        config.write_text(json.dumps(settings), encoding='utf-8')
        tokenizer.write_bytes(b'{}')
        result, boundaries = standalone_proxy.StandaloneProxyCliTests.cli(self, extra=(
            '--deepseek-config', str(config), '--deepseek-secret-store', str(self.deepseek_store),
            '--deepseek-batch-id', 'not-reached', '--deepseek-tokenizer-file', str(tokenizer)))
        self.assertEqual(result.returncode, 2)
        self.assertIn('cannot load the pinned DeepSeek V4 tokenizer file or dependency', result.stderr)
        self.assertEqual((boundaries, self.calls()), ([], []))

    def prepare_money_recovery(self, batch_id, case):
        batch = dict(self.db.execute('SELECT * FROM conversation_canary_batches WHERE batch_id=?',
                                     (batch_id,)).fetchone())
        identity = batch['exact_model_identity']
        historical_start = self.starts - timedelta(minutes=10)
        historical_end = self.starts - timedelta(minutes=1)
        old_start, old_end = utc_text(historical_start), utc_text(historical_end)
        old_batch, session = uuid4().hex, uuid4().hex

        def insert(table, row):
            self.db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                            tuple(row.values()))

        insert('conversation_canary_batches', dict(batch, batch_id=old_batch, status='closed',
               starts_at=old_start, expires_at=old_end, created_at=old_start, updated_at=old_end))
        old_budgets, current_budgets = {}, {}
        for row in self.db.execute("""SELECT b.budget_id,b.project_id,g.scope_json FROM conversation_model_budgets b
                JOIN automation_grants g ON g.grant_id=b.authorization_ref WHERE b.exact_model_identity=?""",
                (identity,)).fetchall():
            terms = dict(json.loads(row['scope_json']), starts_at=old_start, expires_at=old_end)
            with patch.multiple(self, starts=historical_start, expires=historical_end):
                grant = self.grant(budget.BUDGET_GRANT, terms)
            old_budgets[row['project_id']] = budget.activate_budget(self.db, grant, historical_start)
            current_budgets[row['project_id']] = row['budget_id']
        self.db.execute('INSERT INTO harness_sessions VALUES (?,?,?)', (session, self.user, old_start))
        old = dict(call_id=uuid4().hex, user_budget_id=old_budgets[None], project_budget_id=old_budgets[self.project],
                   user_id=self.user, project_id=self.project, session_id=session, turn_id=uuid4().hex,
                   call_ordinal=1, call_stage='planner', exact_model_identity=identity, reserved_amount='0.0010',
                   currency='USD', status='unknown', outcome='failed', created_at=old_start, reserved_at=old_start,
                   dispatched_at=old_start, settled_at=old_end, canary_batch_id=old_batch)
        insert('conversation_model_calls', old)
        call_ids = [old['call_id']]
        if case.startswith('pair-'):
            second_batch, second_call = uuid4().hex, uuid4().hex
            insert('conversation_canary_batches', dict(batch, batch_id=second_batch, status='closed',
                   starts_at=old_start, expires_at=old_end, created_at=old_start, updated_at=old_end))
            insert('conversation_model_calls', dict(old, call_id=second_call, turn_id=uuid4().hex,
                   canary_batch_id=second_batch))
            call_ids.append(second_call)
        if case in ('other-unknown', 'pair-third'):
            insert('conversation_model_calls', dict(old, call_id=uuid4().hex, turn_id=uuid4().hex))
        if case in ('inflight', 'pair-inflight'):
            stamp = utc_text(self.now)
            insert('conversation_model_calls', dict(old, call_id=uuid4().hex, turn_id=uuid4().hex,
                   user_budget_id=current_budgets[None], project_budget_id=current_budgets[self.project],
                   status='reserved', outcome=None, created_at=stamp, reserved_at=stamp, dispatched_at=stamp,
                   settled_at=None, canary_batch_id=batch_id))
        if case == 'unconfirmed':
            return batch_id
        scope = {key: batch[key] for key in ('project_id', 'exact_model_identity', 'starts_at', 'expires_at',
                 'max_calls', 'max_per_call_amount', 'max_total_amount', 'currency', 'metering_kind')}
        new_batch = uuid4().hex
        ack = (dict(acknowledged_unknown_call_ids=call_ids) if len(call_ids) == 2 and case != 'pair-missing'
               else dict(acknowledged_unknown_call_id=old['call_id']))
        grant = self.grant(budget.DEEPSEEK_RECOVERY_GRANT, dict(scope, batch_id=new_batch, **ack))
        budget.create_canary_batch(self.db, batch_id=new_batch, user_id=self.user, authorization_ref=grant,
                                   **dict(scope, starts_at=self.starts, expires_at=self.expires))
        if case.removeprefix('pair-') in ('wrong-batch', 'wrong-project', 'wrong-route', 'wrong-call'):
            key = {'wrong-batch': 'batch_id', 'wrong-project': 'project_id', 'wrong-route': 'exact_model_identity',
                   'wrong-call': 'acknowledged_unknown_call_id'}[case.removeprefix('pair-')]
            self.db.execute('UPDATE automation_grants SET scope_json=json_set(scope_json, ?, ?) WHERE grant_id=?',
                            ('$.' + key, uuid4().hex, grant))
        return new_batch

    def fund_standalone_routes(self):
        standalone_proxy.StandaloneProxyCliTests.prepare(self)
        proxy_batch = self.batch
        settings = self.enroll_deepseek()
        identity = project_model_identity(create_deepseek_client(settings, self.user,
                                          lambda: None, FixtureTokenizer(), self.root))
        preview, confirm = self.scope.preview_model_access, self.scope.confirm_model_access
        with (patch.object(fixtures, 'project_model_identity', return_value=identity),
              patch.object(self.scope, 'preview_model_access', side_effect=lambda *a: preview(*a, role='alternate')),
              patch.object(self.scope, 'confirm_model_access', side_effect=lambda *a: confirm(*a, role='alternate'))):
            fixtures.SubscriptionCliTests.fund(self, subscription=False, max_calls=2)
        deepseek_batch, self.batch = self.batch, proxy_batch
        return settings, deepseek_batch

    def module_flash_case(self, *, hour=2, minute=10, second=0, elapsed=1, day_type='ordinary',
                          bill=None, bad_usage=None, omit_created=False, authorize_tariff=True,
                          reply_overrides=None, failure_rule=None, model_label='deepseek-flash', recovery=None,
                          sent_microsecond=0, created_offset=None, time_deltas=''):
        if not (os.name == 'nt' and os.getenv('STEPHEN_TEST_DEEPSEEK_TOKENIZER')):
            self.skipTest('Windows DPAPI and the pinned official tokenizer file required')
        settings, deepseek_batch = self.fund_standalone_routes()
        if recovery:
            deepseek_batch = self.prepare_money_recovery(deepseek_batch, recovery)
        old_calls = self.calls()
        old_batches = [dict(row) for row in self.db.execute(
            "SELECT * FROM conversation_canary_batches WHERE status='closed' ORDER BY rowid")]
        settings['CANARY_TOKENIZER_VERSION'] = VERSION
        # Auth windows and Broker deadlines use the real clock. The sealed upstream
        # and the tariff measurement share a deterministic synthetic Tuesday clock.
        sent = (self.now-timedelta(days=(self.now.weekday()-1) % 7)).replace(
            hour=hour, minute=minute, second=second, microsecond=sent_microsecond)
        if created_offset is not None:
            reply_overrides = dict(reply_overrides or {}, created=int(sent.timestamp()) + created_offset)
        self.flash_settings(settings, sent, day_type=day_type)
        if not authorize_tariff:
            settings['CANARY_PRICE_SOURCE'] = 'unverified-snapshot'
        config = self.root / 'deepseek.json'
        config.write_text(json.dumps(settings), encoding='utf-8')
        (self.root / 'deepseek-fixture.json').write_text(json.dumps(dict(ref=settings['CANARY_CREDENTIAL_REF'],
            sent=sent.isoformat(), received=(sent+timedelta(seconds=elapsed)).isoformat(),
            max_posts=2 if bill else 1, bad_usage=bad_usage or {}, omit_created=omit_created,
            reply_overrides=reply_overrides or {})), encoding='utf-8')
        tokenizer = Path(os.environ['STEPHEN_TEST_DEEPSEEK_TOKENIZER']).resolve(strict=True)
        turns = ('切到 DeepSeek', 'What is a unit test?') + (('Please try again.',) if recovery or not bill else ())
        result, boundaries = standalone_proxy.StandaloneProxyCliTests.cli(
            self, *turns, pythonpath=tuple(filter(None, os.environ.get('STEPHEN_TEST_DEEPSEEK_DEPS', '').split(os.pathsep))),
            extra=('--deepseek-config', str(config), '--deepseek-secret-store', str(self.deepseek_store),
                   '--deepseek-batch-id', deepseek_batch, '--deepseek-tokenizer-file', str(tokenizer)))
        all_calls = self.calls()
        self.assertEqual(old_calls, all_calls[:len(old_calls)])
        self.assertEqual(old_batches, [dict(row) for row in self.db.execute(
            "SELECT * FROM conversation_canary_batches WHERE status='closed' ORDER BY rowid")])
        rows = all_calls[len(old_calls):]
        self.assertTrue(all(row['canary_batch_id'] == deepseek_batch for row in rows))
        if not authorize_tariff:
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual((boundaries, rows), ([], []))
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Stephen | CLIProxyAPI / ', result.stdout)
        self.assertIn('当前渠道：DeepSeek / deepseek-flash', result.stdout)
        if recovery not in (None, 'confirmed', 'pair-confirmed'):
            self.assertEqual((boundaries, rows), ([], []))
            self.assertNotIn('Fake DeepSeek answered.', result.stdout)
            return
        # No other transport, no hidden retries and no second call after UNKNOWN.
        evidence = [b for b in boundaries if isinstance(b, dict)]
        self.assertEqual([b for b in boundaries if isinstance(b, str)],
                         ['store', 'lease-used', 'DeepSeek POST'] * (2 if bill else 1))
        self.assertEqual(len(evidence), len(rows))
        for call, wire in zip(rows, evidence):
            self.assertEqual(call['currency'], 'USD')
            self.assertEqual(Decimal(call['reserved_amount']),
                Decimal('0.0000003') * wire['wire_bytes'] + Decimal('0.0000012') * wire['max_tokens'])
        print('synthetic ledger:', [{k: row[k] for k in ('call_stage', 'status', 'reserved_amount',
            'actual_cost', 'currency', 'normalized_usage')} for row in rows], flush=True)
        if bill:
            self.assertNotIn('DeepSeek reply rejected:', result.stderr)
            self.assertIn('Fake DeepSeek answered.', result.stdout)
            self.assertIn('本轮 Usage 合计：输入 42 · 输出 18 · 共 60 Token', result.stdout)
            self.assertEqual([(row['call_stage'], row['status'], row['actual_cost']) for row in rows],
                             [('planner', 'known', bill), ('answer', 'known', bill)])
        else:
            diagnostics = [line for line in result.stderr.splitlines() if line.startswith('DeepSeek reply rejected:')]
            self.assertEqual(diagnostics,
                             [f'DeepSeek reply rejected: model={model_label} rule={failure_rule}{time_deltas}'])
            self.assertNotIn('UNTRUSTED_FIXTURE', result.stderr)
            self.assertIn('Usage Planner：不可核验', result.stdout)
            self.assertNotIn('Usage Answer', result.stdout)
            self.assertNotIn('Fake DeepSeek answered.', result.stdout)
            row, = rows
            self.assertEqual((row['call_stage'], row['status'], row['actual_cost'], row['normalized_usage']),
                             ('planner', 'unknown', None, None))

    def test_deepseek_module_recovery_requires_confirmation(self):
        self.module_flash_case(recovery='unconfirmed')

    def test_deepseek_module_recovery_rejects_wrong_batch(self):
        self.module_flash_case(recovery='wrong-batch')

    def test_deepseek_module_recovery_rejects_wrong_project(self):
        self.module_flash_case(recovery='wrong-project')

    def test_deepseek_module_recovery_rejects_wrong_route(self):
        self.module_flash_case(recovery='wrong-route')

    def test_deepseek_module_recovery_rejects_wrong_call(self):
        self.module_flash_case(recovery='wrong-call')

    def test_deepseek_module_recovery_does_not_skip_another_unknown(self):
        self.module_flash_case(recovery='other-unknown')

    def test_deepseek_module_recovery_does_not_skip_another_inflight(self):
        self.module_flash_case(recovery='inflight')

    def test_deepseek_module_recovery_allows_one_independent_qa(self):
        self.module_flash_case(recovery='confirmed', bill='0.000015630')

    def test_deepseek_module_recovery_pair_missing(self):
        self.module_flash_case(recovery='pair-missing')

    def test_deepseek_module_recovery_pair_wrong_batch(self):
        self.module_flash_case(recovery='pair-wrong-batch')

    def test_deepseek_module_recovery_pair_third(self):
        self.module_flash_case(recovery='pair-third')

    def test_deepseek_module_recovery_pair_inflight(self):
        self.module_flash_case(recovery='pair-inflight')

    def test_deepseek_module_recovery_pair_confirmed(self):
        self.module_flash_case(recovery='pair-confirmed', bill='0.000015630')

    def test_deepseek_module_recovery_pair_stops_on_unknown(self):
        self.module_flash_case(recovery='pair-confirmed', reply_overrides={'usage': None}, failure_rule='usage_missing')

    def test_deepseek_module_recovery_stops_on_new_unknown(self):
        self.module_flash_case(recovery='confirmed', reply_overrides={'usage': None}, failure_rule='usage_missing')

    def test_deepseek_module_settles_peak(self):
        self.module_flash_case(bill='0.000015630')

    def test_deepseek_module_settles_off_peak(self):
        self.module_flash_case(hour=4, day_type=None, bill='0.000007815')

    def test_deepseek_module_settles_holiday_off_peak(self):
        self.module_flash_case(day_type='holiday', bill='0.000007815')

    def test_deepseek_module_reports_model_missing_before_usage(self):
        self.module_flash_case(reply_overrides={'model': None, 'usage': None},
                               failure_rule='response_model_missing', model_label='<missing>')

    def test_deepseek_module_reports_exact_returned_model_mismatch(self):
        self.module_flash_case(reply_overrides={'model': 'DeepSeek-V4.1-Flash-1017'},
                               failure_rule='response_model_mismatch', model_label='DeepSeek-V4.1-Flash-1017')

    def test_deepseek_module_redacts_unsafe_model_label(self):
        self.module_flash_case(reply_overrides={'model': 'deepseek-name\nUNTRUSTED_FIXTURE'},
                               failure_rule='response_model_mismatch', model_label='<redacted>')

    def test_deepseek_module_reports_missing_usage(self):
        self.module_flash_case(reply_overrides={'usage': None}, failure_rule='usage_missing')

    def test_deepseek_module_keeps_cache_mismatch_unknown(self):
        self.module_flash_case(bad_usage={'prompt_cache_miss_tokens': 17, 'total_tokens': 31},
                               failure_rule='usage_cache_sum_mismatch')

    def test_deepseek_module_keeps_total_mismatch_unknown(self):
        self.module_flash_case(bad_usage={'total_tokens': 31}, failure_rule='usage_total_mismatch')

    def test_deepseek_module_keeps_missing_created_unknown(self):
        self.module_flash_case(omit_created=True, failure_rule='response_created_missing')

    def test_deepseek_module_accepts_created_in_first_second(self):
        self.module_flash_case(sent_microsecond=750_000, created_offset=0, bill='0.000015630')

    def test_deepseek_module_accepts_created_in_last_second(self):
        self.module_flash_case(sent_microsecond=750_000, created_offset=1, bill='0.000015630')

    def test_deepseek_module_accepts_created_before_send_in_same_tier(self):
        self.module_flash_case(sent_microsecond=750_000, created_offset=-1, bill='0.000015630')

    def test_deepseek_module_accepts_created_second_ending_at_tariff_boundary(self):
        self.module_flash_case(hour=3, minute=59, second=57, created_offset=2, bill='0.000015630')

    def test_deepseek_module_rejects_created_across_tariff_boundary(self):
        self.module_flash_case(hour=4, minute=0, created_offset=-1, failure_rule='tariff_changed_during_request')

    def test_deepseek_module_rejects_unknown_tier_in_created_second(self):
        self.module_flash_case(hour=4, minute=0, created_offset=-1, day_type=None,
                               failure_rule='tariff_day_type_unknown')

    def test_deepseek_module_checks_usage_after_created_before_send(self):
        self.module_flash_case(sent_microsecond=750_000, created_offset=-1, bad_usage={'total_tokens': 31},
                               failure_rule='usage_total_mismatch')

    def test_deepseek_module_rejects_created_before_authorization(self):
        self.module_flash_case(created_offset=-8*86400, failure_rule='response_created_outside_request',
                               time_deltas=' created_minus_sent_s=-3600 created_minus_received_s=-3600')

    def test_deepseek_module_bounds_created_diagnostics(self):
        self.module_flash_case(sent_microsecond=750_000, created_offset=10**30,
            failure_rule='response_created_outside_request',
            time_deltas=' created_minus_sent_s=3600 created_minus_received_s=3600')

    def test_deepseek_module_keeps_unknown_holiday_status_unknown(self):
        self.module_flash_case(day_type=None, failure_rule='tariff_day_type_unknown')

    def test_deepseek_module_keeps_cross_tariff_window_unknown(self):
        self.module_flash_case(hour=3, minute=59, second=59, elapsed=2,
                               failure_rule='tariff_changed_during_request')

    def test_deepseek_module_refuses_unapproved_tariff_before_dispatch(self):
        self.module_flash_case(authorize_tariff=False)

    def test_switch_both_ways_with_exact_routes_and_usage(self):
        self.prepare()
        output = self.run_cli(['Explain DeepSeek in one sentence.', '切到 DeepSeek', 'What is a unit test?',
                               '请切回 CLIProxyAPI。', 'What is a function?'])
        self.assertIn('当前渠道：DeepSeek / deepseek-flash', output)
        self.assertIn(f'当前渠道：CLIProxyAPI / {self.model}', output)
        self.assertEqual([self.model] * 4, [req[1]['model'] for req in self.requests])
        self.assertEqual(2, len(self.deepseek_calls))
        self.assertIn('Fake DeepSeek answered.', output)
        self.assertEqual(2, output.count('本轮 Usage 合计：输入 24 · 输出 12 · 共 36 Token'))
        self.assertIn('Usage Planner：输入 21 · 输出 9 · 共 30 Token', output)
        self.assertIn('Usage Answer：输入 21 · 输出 9 · 共 30 Token', output)
        self.assertIn('本轮 Usage 合计：输入 42 · 输出 18 · 共 60 Token', output)
        rows = self.calls()
        self.assertEqual(['subscription_calls']*2 + ['money']*2 + ['subscription_calls']*2,
                         [row['metering_kind'] for row in rows])
        self.assertEqual([self.proxy_batch]*2 + [self.deepseek_batch]*2 + [self.proxy_batch]*2,
                         [row['canary_batch_id'] for row in rows])
        self.assertEqual(1, len({row['session_id'] for row in rows}))
        self.assertEqual(3, len({row['turn_id'] for row in rows}))
        self.assertEqual({'known'}, {row['status'] for row in rows})
        self.assertEqual({'0.000039'}, {row['actual_cost'] for row in rows if row['metering_kind'] == 'money'})
        self.assertTrue(all(row['actual_cost'] is None for row in rows if row['metering_kind'] == 'subscription_calls'))

    def test_missing_project_authorization_never_dispatches_or_falls_back(self):
        self.prepare(authorize=False)
        output = self.run_cli(['切到 DeepSeek', 'What is a unit test?'])
        self.assertIn('当前项目问答授权', output)
        self.assertEqual(([], [], []), (self.requests, self.deepseek_calls, self.calls()))

    def test_closed_monetary_batch_never_dispatches(self):
        self.prepare()
        self.db.execute("UPDATE conversation_canary_batches SET status='closed' WHERE batch_id=?",
                        (self.deepseek_batch,))
        output = self.run_cli(['切到 DeepSeek', 'What is a unit test?'])
        self.assertIn('暂时无法规划', output)
        self.assertEqual(([], [], []), (self.requests, self.deepseek_calls, self.calls()))

    def test_revoked_broker_grant_never_reaches_either_upstream(self):
        self.prepare()
        self.deepseek_granted = False
        output = self.run_cli(['切到 DeepSeek', 'What is a unit test?'])
        self.assertNotIn('Fake DeepSeek answered.', output)
        self.assertEqual(([], []), (self.requests, self.deepseek_calls))

    def test_deepseek_unverified_answer_is_not_shown_as_success(self):
        self.prepare()
        self.unverified_answer = True
        output = self.run_cli(['切到 DeepSeek', 'What is a unit test?'])
        self.assertIn('Usage Answer：不可核验', output)
        self.assertIn('本轮 Usage 合计：不可核验', output)
        self.assertNotIn('Fake DeepSeek answered.', output)
        self.assertEqual((0, 2), (len(self.requests), len(self.deepseek_calls)))
        self.assertEqual([('planner', 'known'), ('answer', 'unknown')],
                         [(row['call_stage'], row['status']) for row in self.calls()])

    def test_unconfigured_route_blocks_instead_of_using_default(self):
        self.prepare(authorize=False)
        output = self.run_cli(['切到 DeepSeek', 'What is a unit test?', '切回 CLIProxyAPI'], deepseek=False)
        self.assertIn('所选渠道未配置，未派发请求', output)
        self.assertEqual(([], [], []), (self.requests, self.deepseek_calls, self.calls()))

    def test_deepseek_failure_is_unknown_and_stops_without_answer(self):
        self.prepare()
        self.deepseek_failure = True
        output = self.run_cli(['切到 DeepSeek', 'What is a unit test?', 'Please try again.'])
        self.assertIn('Usage Planner：不可核验', output)
        self.assertIn('本轮 Usage 合计：不可核验', output)
        self.assertNotIn('Fake DeepSeek answered.', output)
        self.assertEqual((0, 1), (len(self.requests), len(self.deepseek_calls)))
        row, = self.calls()
        self.assertEqual(('planner', 'unknown'), (row['call_stage'], row['status']))

    @skipUnless(create_pipe_input, 'optional TUI dependency is absent')
    def test_tui_header_updates_both_ways_without_model_dispatch(self):
        # Windows asyncio uses a local socketpair. Create it before the Fake's socket guard.
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        run_async = asyncio.run
        self.prepare()
        rendered = []
        failures = []

        control = layout.FormattedTextControl

        def record_header(text, *args, **kwargs):
            def observed():
                value = text()
                if value.startswith((' 模型', ' 可以输入')):
                    rendered.append(value)
                return value
            return control(observed, *args, **kwargs)

        def wait_for(text, start=0):
            deadline = monotonic() + 8
            while monotonic() < deadline:
                if text in ''.join(rendered[start:]):
                    return len(rendered)
                sleep(.01)
            raise AssertionError(f'did not render {text!r}')

        run_tui = tui.run_tui

        def drive(foreground):
            with create_pipe_input() as pipe:
                def actor():
                    try:
                        wait_for(f'CLIProxyAPI / {self.model}')
                        start = wait_for('可以输入')
                        pipe.send_text('切到 DeepSeek\x1b[15~')
                        wait_for('DeepSeek / deepseek-flash', start)
                        start = wait_for('可以输入', start)
                        pipe.send_text('切回 CLIProxyAPI\x1b[15~')
                        wait_for(f'CLIProxyAPI / {self.model}', start)
                    except Exception as exc:
                        failures.append(exc)
                    finally:
                        pipe.send_text('\x1b[21~')
                        sleep(.2)

                worker = Thread(target=actor)
                worker.start()
                try:
                    return run_tui(foreground, input=pipe, output=DummyOutput())
                finally:
                    worker.join()

        with (patch.object(tui, 'run_tui', side_effect=drive),
              patch.object(asyncio, 'run', side_effect=lambda coro: run_async(coro, loop_factory=lambda: loop)),
              patch.object(layout, 'FormattedTextControl', side_effect=record_header)):
            self.run_cli(use_tui=True)
        if failures:
            raise failures[0]
        self.assertEqual(([], [], []), (self.requests, self.deepseek_calls, self.calls()))
