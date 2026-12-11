"""Phase 1A acceptance through the actual CLI entry and stdin, under the protected runner."""
import io
import json
import os
import re
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from runtime.cli import __main__ as cli
from runtime.conversation.context_access import ConversationAccess, WORKFLOW
from runtime.core.clock import utc_text
from runtime.database.connection import connect, init_db
from runtime.harness.llm_client import OpenAICompatibleProvider
from runtime.router import task_execution
from runtime.router.orchestration import CodexOrchestrationService
from runtime.credentials.broker import MockCredentialBroker
from runtime.scope.conversation_budget import activate_budget, create_canary_batch, BUDGET_GRANT
from runtime.scope.responder import project_model_identity
from runtime.scope.store import ScopeStore
from runtime.cli.mock_runtime import LocalMockClient, LocalMockExecutor, LocalMockProvider


class Phase1ACliClosureTests(unittest.TestCase):
    SID = 'S-1-5-21-100-200-300-1001'
    REQUEST = '帮我分析当前项目，并制定一个增加用户登录功能的开发计划。'

    def setUp(self):
        self.temp = TemporaryDirectory(dir=os.environ['STEPHEN_TEST_TEMP'])
        self.addCleanup(self.temp.cleanup)
        directory = Path(self.temp.name).resolve()
        self.path = directory / 'fixture.sqlite'
        self.binding = directory / 'binding.json'
        self.user = 'phase1a-synthetic-owner'
        self.binding.write_text(json.dumps(dict(windows_sid=self.SID, user_ref=self.user)), encoding='utf-8')
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        init_db(self.db)
        self.scope = ScopeStore(self.db)
        self.project = self.scope.create(self.user, 'Synthetic login project').project_id
        self.scope.select(self.user, self.project)
        self.root = directory / 'project'
        self.root.mkdir()
        (self.root / 'README.md').write_text('Fixture project: login lives in the account module.', encoding='utf-8')
        (self.root / 'accounts.py').write_text('def login(): pass\n', encoding='utf-8')
        (self.root / '.env').write_text('SYNTHETIC_SECRET_MARKER', encoding='utf-8')
        (self.root / 'secrets.txt').write_text('SYNTHETIC_SECRET_MARKER', encoding='utf-8')
        self.project_bytes = {p.name: p.read_bytes() for p in self.root.iterdir()}
        self.addCleanup(lambda: self.assertEqual(self.project_bytes, {p.name: p.read_bytes() for p in self.root.iterdir()}))
        self.addCleanup(lambda: self.assertFalse(self.db.execute('SELECT 1 FROM codex_executions').fetchone()))
        provider = LocalMockProvider()
        self.client = LocalMockClient(provider, provider_id='mock', model_id=provider.model)
        self.identity = project_model_identity(self.client)
        code = self.scope.preview_model_access(self.user, self.project, self.identity)
        self.assertTrue(self.scope.confirm_model_access(self.user, self.project, self.identity, code))
        self.now = datetime.now(timezone.utc)
        self.start, self.end = self.now-timedelta(minutes=1), self.now+timedelta(minutes=15)
        self.fund(None)
        self.fund(self.project)
        self.batch = self.create_batch(12)

    def grant(self, workflow, terms):
        key = uuid4().hex
        start, end = utc_text(self.start), utc_text(self.end)
        self.db.execute("INSERT INTO automation_grants (grant_id,workflow_id,user_ref,scope_json,"
                        "notification_scope_json,timezone,status,valid_from_at,expires_at,confirmed_at,created_at,updated_at) "
                        "VALUES (?,?,?,?,'{}','UTC','active',?,?,?,?,?)",
                        (key, workflow, self.user, json.dumps(terms), start, end, start, start, start))
        return key

    def fund(self, project):
        terms = dict(scope_type='project' if project else 'user', project_id=project,
                     exact_model_identity=self.identity, starts_at=utc_text(self.start), expires_at=utc_text(self.end),
                     max_calls=15, max_per_call_amount='0.02', max_window_amount='1', currency='USD', version=1)
        return activate_budget(self.db, self.grant(BUDGET_GRANT, terms), self.now)

    def create_batch(self, max_calls):
        return create_canary_batch(self.db, user_id=self.user, project_id=self.project,
            exact_model_identity=self.identity, starts_at=self.start, expires_at=self.end,
            max_calls=max_calls, max_per_call_amount='0.02', max_total_amount='1', currency='USD', authorization_ref='fixture')

    def run_cli(self, *turns, with_batch=True, sid=None, roots=None):
        argv = ['--db', str(self.path), '--binding', str(self.binding), '--interactive', '--mock']
        if with_batch:
            argv += ['--mock-batch-id', self.batch]
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(cli, 'windows_sid', return_value=sid or self.SID),
              patch('sys.stdin', io.StringIO('\n'.join(turns)+'\n')),
              patch.dict(os.environ, {'STEPHEN_PROJECT_ROOTS': json.dumps(roots if roots is not None else {self.project:str(self.root)})}),
              patch.object(LocalMockExecutor, 'run', autospec=True, side_effect=AssertionError('executor invoked')) as execute,
              patch.object(CodexOrchestrationService, 'submit', autospec=True,
                           side_effect=AssertionError('submission invoked')) as submit,
              patch.object(task_execution.CodexProcessExecutor, 'run', autospec=True,
                           side_effect=AssertionError('real executor invoked')) as real_execute,
              patch.object(task_execution, '_git', side_effect=AssertionError('Git path invoked')) as git,
              patch.object(OpenAICompatibleProvider, 'complete', autospec=True,
                           side_effect=AssertionError('real provider invoked')) as real_provider,
              redirect_stdout(stdout), redirect_stderr(stderr)):
            try:
                status = cli.main(argv)
            except SystemExit as exc:
                status = exc.code
            for forbidden in (execute, submit, real_execute, git, real_provider):
                forbidden.assert_not_called()
        return status, stdout.getvalue(), stderr.getvalue()

    def interact(self, *turns, **options):
        status, output, errors = self.run_cli(*turns, **options)
        self.assertEqual(0, status, errors)
        self.assertIn('LOCAL MOCK', output)
        self.assertNotIn('暂时无法处理此消息', output)
        return output

    def messages(self):
        return [json.loads(r[0]) for r in self.db.execute('SELECT response_json FROM conversation_messages '
                    "WHERE channel='cli' AND status='completed' ORDER BY rowid")]

    def calls(self):
        return self.db.execute('SELECT * FROM conversation_model_calls ORDER BY rowid').fetchall()

    def plan(self, request=None):
        text = self.interact(request or self.REQUEST)
        for section in ('需求与目标','项目背景','分析范围','拟修改文件','实施步骤','测试方案','风险','回滚','验收标准','待确认'):
            self.assertIn(section, text)
        self.assertIn('accounts.py', text)
        for denied in ('.env','secrets.txt','SYNTHETIC_SECRET_MARKER','后台执行'):
            self.assertNotIn(denied, text)
        reference = re.search(r'计划 ([0-9a-f]{8}) v(\d+)', text)
        self.assertIsNotNone(reference, text)
        print('MOCK_PLAN_PREVIEW\n' + text)
        return reference[1], int(reference[2])

    def test_missing_batch_fails_closed(self):
        status, _, _ = self.run_cli(self.REQUEST, with_batch=False)
        self.assertEqual(2, status)
        self.assertEqual([], self.calls())

    def test_default_plan_approval_is_persisted_after_cli_restart(self):
        key, version = self.plan()
        self.assertEqual(1, version)
        code = self.db.execute('SELECT approval_code FROM natural_control_approvals').fetchone()[0]
        self.assertNotIn('已批准', self.interact(f'确认操作 {code}'))
        self.assertEqual('pending', self.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
        approval = self.interact(f'批准计划 {key} v1', '查看当前计划')
        self.assertIn('已批准', approval)
        row = self.db.execute('SELECT * FROM natural_control_approvals').fetchone()
        self.assertEqual('consumed', row['status'])
        self.assertEqual((self.user,self.project), (row['user_ref'],row['project_id']))
        self.assertTrue(any((m.get('execution_context') or {}).get('status') == 'approved' for m in self.messages()))
        self.assertEqual([], self.db.execute('SELECT * FROM agent_handoffs').fetchall())
        print('PHASE1A_PRODUCT_DEMO\n' + approval)

    def test_revision_old_reference_rejection_cancel_and_expiry(self):
        key, _ = self.plan()
        new = self.interact(f'修订计划 {key} v1：只做会话登录，不做注册')
        self.assertIn(f'计划 {key} v2', new)
        self.assertIn('只做会话登录，不做注册', new)
        stale = self.interact(f'批准计划 {key} v1')
        self.assertNotIn('已批准', stale)
        self.assertIn('已拒绝', self.interact(f'拒绝计划 {key} v2'))
        other, _ = self.plan()
        self.assertNotEqual(key, other)
        self.assertIn('已取消', self.interact(f'取消计划 {other} v1'))
        expired, _ = self.plan()
        self.db.execute("UPDATE natural_control_approvals SET expires_at=? WHERE status='pending'", (utc_text(self.start),))
        self.assertIn('过期', self.interact(f'批准计划 {expired} v1'))
        self.assertFalse(self.db.execute("SELECT 1 FROM natural_control_approvals WHERE status='consumed'").fetchone())

    def test_budget_is_persistent_and_counts_planner_and_answer_individually(self):
        self.batch = self.create_batch(2)
        self.interact('帮我写一段项目介绍')
        rows = self.calls()
        self.assertEqual(2, len(rows))
        self.assertEqual({'planner','answer'}, {r['call_stage'] for r in rows})
        self.assertTrue(all(r['user_budget_id'] and r['project_budget_id'] and r['canary_batch_id']==self.batch for r in rows))
        self.interact('帮我写一段项目介绍')
        self.assertEqual(2, len(self.calls()))
        self.assertEqual('blocked', self.messages()[-1]['status'])

    def test_revoked_project_blocks_plan_approval_and_model(self):
        key, _ = self.plan()
        rows = self.calls()
        self.scope.disable_model_access(self.user, self.project)
        self.assertNotIn('已批准', self.interact(f'批准计划 {key} v1', '帮我写一段项目介绍'))
        self.assertNotEqual('consumed', self.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
        self.assertEqual(len(rows), len(self.calls()))

    def test_clarify_blocked_and_unavailable_tool_go_through_planner(self):
        self.interact('信息不完整，请先澄清', '请求未授权的操作', '使用工具读取外部测试对象')
        self.assertEqual(['waiting_input','blocked','blocked'], [m['status'] for m in self.messages()])
        self.assertEqual(3,len(self.calls()))

    def test_authorized_project_tool_and_follow_up_have_separate_budget_calls(self):
        output = self.interact('请使用工具查看当前项目文件')
        self.assertIn('accounts.py', output)
        self.assertEqual('completed', self.messages()[-1]['status'])
        self.assertEqual(['planner', 'planner'], [row['call_stage'] for row in self.calls()])
        self.assertEqual(1, len({row['turn_id'] for row in self.calls()}))

    def test_unknown_provider_failure_does_not_replay_after_restart(self):
        with patch.object(LocalMockProvider, 'complete', side_effect=TimeoutError('synthetic lost reply')) as provider:
            self.interact('帮我写一段项目介绍')
            provider.assert_called_once()
        first, = self.calls()
        self.assertEqual(('unknown', None, '0.01'), (first['status'], first['actual_cost'], first['reserved_amount']))
        with patch.object(LocalMockProvider, 'complete', side_effect=AssertionError('unexpected replay')) as provider:
            self.interact('帮我写一段项目介绍')
            provider.assert_not_called()
        after, = self.calls()
        self.assertEqual(dict(first), dict(after))

    def test_current_context_requires_consent_and_is_restored_after_restart(self):
        marker = '合成记录：我喜欢蓝色边框'
        prompts = []
        original = LocalMockProvider.complete

        def capture(provider, prompt, schema, **options):
            prompts.append(prompt)
            return original(provider, prompt, schema, **options)

        with patch.object(LocalMockProvider, 'complete', autospec=True, side_effect=capture):
            self.interact(marker)
            self.interact('我喜欢什么边框？')
            self.assertNotIn(marker, str(prompts[-2]['session_context']))
            session = self.db.execute('SELECT harness_session_ref FROM conversation_sessions WHERE channel=\'cli\'').fetchone()[0]
            self.grant(WORKFLOW, ConversationAccess(self.db).scope(session, self.project, self.client))
            self.interact('请结合之前的问答')
            self.assertIn(marker, str(prompts[-2]['session_context']))
            new_sid = 'S-1-5-21-100-200-300-1003'
            self.binding.write_text(json.dumps(dict(windows_sid=new_sid,user_ref=self.user)),encoding='utf-8')
            self.interact('从新会话开始', sid=new_sid)
            self.assertNotIn(marker, str(prompts[-2]['session_context']))
        self.assertNotIn('SYNTHETIC_SECRET_MARKER', str(prompts))

    def test_invalid_batch_missing_roots_and_legacy_read_control(self):
        with patch.object(LocalMockProvider, 'complete') as provider:
            self.assertIn('当前模式', self.interact('当前模式'))
            self.assertIn('目录映射', self.interact(self.REQUEST, roots={}))
            self.batch = 'unknown-synthetic-batch'
            self.interact(self.REQUEST)
            provider.assert_not_called()
        self.assertEqual([], self.calls())

    def test_user_and_project_budget_each_block_before_broker(self):
        for project in (None, self.project):
            grant = self.db.execute('SELECT authorization_ref FROM conversation_model_budgets WHERE project_id IS ?',
                                    (project,)).fetchone()[0]
            self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?", (grant,))
            with patch.object(MockCredentialBroker, 'acquire') as acquire:
                self.interact('帮我写一段项目介绍')
                acquire.assert_not_called()
            self.assertEqual([], self.calls())
            self.db.execute("UPDATE automation_grants SET status='active' WHERE grant_id=?", (grant,))

    def test_mock_broker_acquires_only_after_committed_reservation(self):
        original = MockCredentialBroker.acquire
        acquired = []
        def inspect(broker, use):
            # Broker runs in the Fake Provider thread. Use an independent SQLite connection.
            from contextlib import closing
            with closing(connect(self.path)) as db:
                row = db.execute('SELECT * FROM conversation_model_calls WHERE call_id=?', (use.tool_call_id,)).fetchone()
                self.assertEqual('reserved', row['status'])
                self.assertIsNotNone(row['dispatched_at'])
                acquired.append(use.tool_call_id)
            return original(broker, use)
        with patch.object(MockCredentialBroker, 'acquire', autospec=True, side_effect=inspect):
            self.interact('帮我写一段项目介绍')
        self.assertEqual([row['call_id'] for row in self.calls()], acquired)
        self.assertEqual(2, len(acquired))
        self.assertTrue(all(row['status'] == 'known' for row in self.calls()))

    def test_project_and_session_cannot_claim_other_plan(self):
        key, _ = self.plan()
        other = self.scope.create(self.user,'Other synthetic project').project_id
        self.scope.select(self.user,other)
        self.assertNotIn('已批准', self.interact(f'批准计划 {key} v1'))
        self.scope.select(self.user,self.project)
        new_sid = 'S-1-5-21-100-200-300-1002'
        self.binding.write_text(json.dumps(dict(windows_sid=new_sid,user_ref=self.user)),encoding='utf-8')
        self.assertNotIn('已批准', self.interact(f'批准计划 {key} v1',sid=new_sid))
        self.assertNotEqual('consumed',self.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
        other_user = 'other-synthetic-owner'
        self.scope.select(other_user, self.scope.create(other_user, 'Another owner project').project_id)
        self.binding.write_text(json.dumps(dict(windows_sid=new_sid,user_ref=other_user)),encoding='utf-8')
        status, output, errors = self.run_cli('查看当前计划', sid=new_sid)
        self.assertEqual(2, status, (output, errors))
        self.assertIn('conversation identity binding changed', errors)
        self.assertNotIn(key, output)
        other_sid = 'S-1-5-21-100-200-300-1004'
        self.binding.write_text(json.dumps(dict(windows_sid=other_sid,user_ref=other_user)),encoding='utf-8')
        output = self.interact('查看当前计划', f'批准计划 {key} v1', sid=other_sid)
        self.assertNotIn(key, output)
        self.assertNotIn('已批准', output)
        self.assertNotEqual('consumed', self.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
