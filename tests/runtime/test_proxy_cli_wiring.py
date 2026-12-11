"""Actual CLI and Broker HTTP transport against one ephemeral Fake endpoint."""
import io
import ipaddress
import json
import os
import socket
import sqlite3
import subprocess
import threading
import time
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from runtime.cli import __main__ as cli
from runtime.credentials.broker import MockCredentialBroker
from runtime.credentials.model_transport import model_resource
from runtime.harness.assistant_instructions import CHAPTERS
from runtime.router.task_execution import CodexProcessExecutor
from runtime.scope.responder import project_model_identity
from tests.runtime import test_subscription_cli as fixtures


class ProxyCliTests(unittest.TestCase):
    setUp = fixtures.SubscriptionCliTests.setUp
    grant = fixtures.SubscriptionCliTests.grant
    project_env = fixtures.SubscriptionCliTests.project_env
    calls = fixtures.SubscriptionCliTests.calls

    def start_upstream(self):
        self.requests = []
        self.replies = []
        self.sessions = []
        self.other_methods = []
        (self.root / 'ASSISTANT.md').write_text(''.join(f'## {chapter}\nSynthetic instructions.\n' for chapter in CHAPTERS),
                                              encoding='utf-8')
        case = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                case.requests.append((self.path, request, self.headers.get('Authorization')))
                status, extra = case.replies.pop(0) if case.replies else (200, {})
                if status == 'timeout':
                    time.sleep(0.5)
                    return
                planner = request['response_format']['json_schema']['name'] == 'harness_plan'
                text = ({'goal': '回答问题', 'user_intent': '普通问答', 'candidate_capability': 'DIRECT'}
                        if planner else {'response': 'Fake upstream answered.'})
                body = json.dumps({'model': request['model'], 'choices': [{'message': {'content': json.dumps(text)}}],
                    'usage': {'prompt_tokens': 12, 'completion_tokens': 6, 'total_tokens': 18}, **extra}).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                if status in (307, 308):
                    self.send_header('Location', '/unexpected-second-post')
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                case.other_methods.append(self.path)
                self.send_error(405)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        self.endpoint = f'http://{host}:{port}/v1/chat/completions'
        self.model = 'synthetic-proxy-model'
        resource = model_resource(self.endpoint, self.model)
        broker = MockCredentialBroker(lambda grant, user, account, bound: (grant, user, account, bound) ==
            ('fixture-grant', self.user, 'fixture-account', resource))
        metadata = broker.bind_mock(provider='local-proxy', local_user_ref=self.user, account_ref='fixture-account',
            client_binding_ref='fixture-client', provider_binding_ref='openai-chat-completions/v1',
            granted_scopes=('model.complete',), access_expires_at=self.expires)
        self.broker = broker
        self.settings = dict(endpoint=self.endpoint, model=self.model, credential_ref=metadata.credential_ref,
            account_ref=metadata.account_ref, client_binding_ref=metadata.client_binding_ref,
            binding_revision=metadata.binding_revision, model_grant_ref='fixture-grant', expires_at=self.expires.isoformat(),
            assistant_root=str(self.root))
        self.config = self.root / 'proxy.json'
        self.config.write_text(json.dumps(self.settings), encoding='utf-8')
        test_token = type('FakeSecrets', (), {'access_token': lambda _, ref, rev: 'SYNTHETIC_ONLY'})()
        def session():
            self.sessions.append(True)
            return nullcontext((broker, test_token))
        self.session = session
        connect = socket.socket.connect
        def only_fixture(sock, address):
            if address != (host, port) or not ipaddress.ip_address(address[0]).is_loopback:
                raise AssertionError('only the ephemeral Fake listener may receive traffic')
            return connect(sock, address)
        resolve = socket.getaddrinfo
        def only_fixture_address(name, target_port, *args, **kwargs):
            if (name, target_port) != (host, port):
                raise AssertionError('only the Fake endpoint address may be resolved')
            return resolve(name, target_port, *args, **kwargs)
        connect_db = sqlite3.connect
        def only_fixture_db(path, *args, **kwargs):
            uri = self.path.resolve().as_uri()
            if (path not in (uri + '?mode=ro', uri + '?mode=rw')
                    and os.path.normcase(os.path.abspath(path)) != os.path.normcase(str(self.path))):
                raise AssertionError('only this temporary fixture database may be opened')
            return connect_db(path, *args, **kwargs)
        for guard in (patch.object(sqlite3, 'connect', only_fixture_db),
                      patch.object(socket, 'getaddrinfo', only_fixture_address),
                      patch.object(subprocess, 'Popen', side_effect=AssertionError('no child process')),
                      patch.object(CodexProcessExecutor, 'run', side_effect=AssertionError('no Codex')),
                      patch.object(socket.socket, 'connect', only_fixture),
                      patch.object(socket.socket, 'connect_ex', side_effect=AssertionError('no connect_ex')),
                      patch.object(socket.socket, 'sendto', side_effect=AssertionError('no UDP'))):
            guard.start()
            self.addCleanup(guard.stop)

    def fund_proxy(self):
        from runtime.cli.proxy_runtime import create_proxy_client
        identity = project_model_identity(create_proxy_client(self.settings, self.user, self.session))
        with patch.object(fixtures, 'project_model_identity', return_value=identity):
            fixtures.SubscriptionCliTests.fund(self, subscription=True)

    def cli(self, *turns, session=True):
        output, errors = io.StringIO(), io.StringIO()
        argv = ['--db', str(self.path), '--binding', str(self.binding), '--interactive', '--proxy-config',
                str(self.config), '--proxy-batch-id', getattr(self, 'batch', 'not-needed')]
        with (patch.object(cli, 'windows_sid', return_value=fixtures.SID), patch.dict(os.environ, self.project_env()),
              patch('sys.stdin', io.StringIO('\n'.join(turns)+'\n')), redirect_stdout(output), redirect_stderr(errors)):
            try:
                code = cli.main(argv, **({'credential_session': self.session} if session else {}))
            except SystemExit as err:
                code = err.code
        return code, output.getvalue(), errors.getvalue()

    def test_requires_broker_before_request(self):
        self.start_upstream()
        with patch.object(cli, 'connect', side_effect=AssertionError('no database before Broker')):
            code, _, errors = self.cli('request', session=False)
        self.assertEqual(2, code)
        self.assertIn('Broker', errors)
        self.assertEqual([], self.requests)

    def test_direct_and_five_persistent_dispatches(self):
        self.start_upstream()
        self.fund_proxy()
        for turn in ('第一轮', '第二轮'):
            code, output, errors = self.cli(turn)
            self.assertEqual(0, code, errors)
            self.assertIn('Fake upstream answered.', output)
        self.assertIn('对话预算不允许继续', self.cli('只够 Planner')[1])
        self.cli('第六次无权派发')
        self.assertEqual(5, len(self.requests))
        self.assertEqual(5, len(self.sessions))
        for path, request, header in self.requests:
            self.assertEqual('/v1/chat/completions', path)
            self.assertEqual(self.model, request['model'])
            self.assertEqual('Bearer SYNTHETIC_ONLY', header)
            self.assertNotIn('max_completion_tokens', request)
            self.assertNotIn('max_tokens', request)
        rows = self.calls()
        self.assertEqual(['planner', 'answer', 'planner', 'answer', 'planner'], [r['call_stage'] for r in rows])
        self.assertTrue(all(r['status'] == 'known' and r['normalized_usage']
                            and r['actual_cost'] is None and r['currency'] is None for r in rows))
        self.assertFalse(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def failure(self, status, fields, expected):
        self.start_upstream()
        self.fund_proxy()
        self.replies.append((status, fields))
        code, output, errors = self.cli('遇到上游错误')
        self.assertEqual(0, code, errors)
        self.assertIn(expected, output)
        self.cli('重开仍不重放')
        self.assertEqual(1, len(self.requests))
        self.assertEqual([], self.other_methods)
        row, = self.calls()
        self.assertEqual(('unknown', None, None), (row['status'], row['actual_cost'], row['currency']))

    def test_balance_rejection(self):
        self.failure(402, {}, '上游额度不足')

    def test_rate_limit_is_distinct(self):
        self.failure(429, {}, '上游请求限流')

    def test_307_is_not_followed(self):
        self.failure(307, {}, '失败')

    def test_308_is_not_followed(self):
        self.failure(308, {}, '失败')

    def test_missing_usage_keeps_unknown(self):
        self.failure(200, {'usage': None}, '无法核验')

    def test_mismatched_model_keeps_unknown(self):
        self.failure(200, {'model': 'different-model'}, '无法核验')

    def test_changed_exact_route_requires_its_own_batch(self):
        self.start_upstream()
        self.fund_proxy()
        self.settings['model'] = 'different-model'
        self.config.write_text(json.dumps(self.settings), encoding='utf-8')
        code, _, errors = self.cli('request')
        self.assertEqual(0, code, errors)
        self.assertEqual(([], [], []), (self.requests, self.sessions, self.calls()))

    def test_non_loopback_is_rejected_before_broker(self):
        self.start_upstream()
        self.settings['endpoint'] = 'https://example.invalid/v1/chat/completions'
        self.config.write_text(json.dumps(self.settings), encoding='utf-8')
        code, _, errors = self.cli('request')
        self.assertEqual(2, code)
        self.assertIn('invalid CLIProxyAPI', errors)
        self.assertEqual(([], [], []), (self.requests, self.sessions, self.calls()))

    def test_revoked_broker_binding_rejects_before_http(self):
        self.start_upstream()
        self.fund_proxy()
        self.broker.revoke(self.settings['credential_ref'], self.user, 'synthetic revocation')
        self.cli('request')
        self.cli('try again')
        self.assertEqual([], self.requests)
        self.assertEqual(1, len(self.sessions))
        row, = self.calls()
        self.assertEqual('unknown', row['status'])

    def test_codex_decision_previews_without_execution(self):
        self.start_upstream()
        self.fund_proxy()
        message = json.dumps({'goal': 'login support', 'user_intent': 'development',
                              'candidate_capability': 'CODEX'})
        self.replies.append((200, {'choices': [{'message': {'content': message}}]}))
        code, output, errors = self.cli('plan login support')
        self.assertEqual(0, code, errors)
        self.assertIn('待审批', output)
        self.assertEqual(1, len(self.requests))
        self.assertFalse(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def test_timeout_is_not_replayed(self):
        with patch('runtime.cli.proxy_runtime.PROXY_TIMEOUT', 0.1):
            self.failure('timeout', {}, '上游请求超时')
