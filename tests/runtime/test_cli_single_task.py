"""Current CLI's approved plan to single Task workflow; no real Codex or models."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from runtime.cli import __main__ as cli
from runtime.cli.mock_runtime import LocalMockClient, LocalMockExecutor, LocalMockProvider
from runtime.router import codex_cli, orchestration, windows_job
from runtime.router.task_execution import ClaudeCodeProcessExecutor, CodexProcessExecutor
from runtime.scope.responder import project_model_identity
from runtime.scope.store import ScopeStore
from tests.runtime import test_codex_orchestration as execution_fixtures
from tests.runtime import test_codex_task_execution as task_fixtures
from tests.runtime import test_phase1a_cli_closure as plan_fixtures


class CliSingleTaskTests(unittest.TestCase):
    def setUp(self):
        self.fixture = task_fixtures.CodexTaskExecutionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.db, self.root = self.fixture.db, self.fixture.root.resolve()
        self.tree = self.fixture.tree.resolve()
        (self.root / 'app.py').write_text('VALUE = 0\n')
        (self.root / 'untracked.txt').unlink()
        self.path, self.user = self.fixture.f.db_path, self.fixture.f.user
        self.project = self.fixture.f.project.project_id
        self.task = self.fixture.f.task.task_id
        self.sid = plan_fixtures.Phase1ACliClosureTests.SID
        self.binding = self.path.parent / 'binding.json'
        self.binding.write_text(json.dumps(dict(windows_sid=self.sid, user_ref=self.user)))
        self.executor = execution_fixtures.ControlledExecutor()
        self.start = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.end = self.start + timedelta(minutes=15)
        self.now = datetime.now(timezone.utc)
        provider = LocalMockProvider()
        self.identity = project_model_identity(LocalMockClient(provider, provider_id='mock', model_id=provider.model))
        scope = ScopeStore(self.db)
        code = scope.preview_model_access(self.user, self.project, self.identity)
        self.assertTrue(scope.confirm_model_access(self.user, self.project, self.identity, code))
        plan_fixtures.Phase1ACliClosureTests.fund(self, None)
        plan_fixtures.Phase1ACliClosureTests.fund(self, self.project)
        self.batch = plan_fixtures.Phase1ACliClosureTests.create_batch(self, 12)
        self.roots = {self.project: str(self.root)}
        self.base = (self.root / 'app.py').read_bytes()
        self.old_popen = subprocess.Popen

    grant = plan_fixtures.Phase1ACliClosureTests.grant

    def cli(self, *turns, task=False, real=False, executor=None):
        args = ['--db', str(self.path), '--binding', str(self.binding), '--interactive']
        if not real:
            args += ['--mock']
        args += ['--task-execution'] if task else ['--mock-batch-id', self.batch]
        if executor:
            args += ['--task-executor', executor]
        def guarded(argv, *args, **kwargs):
            self.assertNotIn('codex', os.path.basename(str(argv[0])).lower())
            self.assertNotIn('claude', os.path.basename(str(argv[0])).lower())
            self.assertFalse(kwargs.get('shell'))
            return self.old_popen(argv, *args, **kwargs)
        def execute_mock(instance, *args, **kwargs):
            return self.executor.run(*args, **kwargs)
        def guarded_job(instance, job, argv, *args, **kwargs):
            self.assertEqual(sys.executable, argv[0])
            self.assertEqual(['-B', '-m', 'unittest', 'test_app'], argv[1:])
            original_job(instance, job, argv, *args, **kwargs)
        original_job = windows_job.JobPopen.__init__
        stdout, stderr = io.StringIO(), io.StringIO()
        lines = (line for turn in turns for line in (turn() if callable(turn) else [turn]))
        class Input(io.StringIO):
            def readline(self, *args):
                line = next(lines, None)
                return '' if line is None else line + '\n'
        with (patch.object(cli, 'windows_sid', return_value=self.sid),
              patch.dict(os.environ, {'STEPHEN_PROJECT_ROOTS': json.dumps(self.roots)}),
              patch('sys.stdin', Input()),
              patch.object(windows_job.JobPopen, '__init__', guarded_job),
              patch('subprocess.Popen', side_effect=guarded),
              patch.object(LocalMockExecutor, 'run', autospec=True, side_effect=execute_mock),
              patch.object(CodexProcessExecutor, 'resolve_model', return_value='fixture-execution-model'),
              patch.object(CodexProcessExecutor, 'preflight', side_effect=AssertionError('real Codex preflight')),
              patch.object(CodexProcessExecutor, 'run', side_effect=AssertionError('real Codex run')),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            try:
                code = cli.main(args)
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def interact(self, *turns, **options):
        code, out, err = self.cli(*turns, **options)
        self.assertEqual(0, code, err)
        print(out, end='')
        return out

    def plan(self, approve=True):
        out = self.interact('计划预览：请基于当前源码制定开发计划，让 VALUE 等于 1。')
        ref = re.search(r'计划 ([0-9a-f]{8} v[0-9]+)｜待审批', out)[1]
        if approve:
            self.assertIn('｜已批准', self.interact(f'批准计划 {ref}'))
        return ref

    def preview(self, ref):
        return f'/task preview {ref} {self.task} "{self.tree}" app.py test_app 30'

    def pending_code(self):
        return self.db.execute("SELECT approval_code FROM natural_control_approvals WHERE status='pending'").fetchone()[0]

    def executions(self):
        return self.db.execute('SELECT * FROM codex_executions ORDER BY rowid').fetchall()

    def assert_zero(self):
        self.assertEqual([], self.executor.calls)
        self.assertEqual([], self.executions())
        self.assertFalse(self.tree.exists())

    def wait_for_terminal(self):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            rows = self.executions()
            if rows:
                path = self.path.parent / 'codex-orchestration' / (rows[0]['execution_id']+'.json')
                try:
                    with orchestration._lock:
                        record = json.loads(path.read_text(encoding='utf-8'))
                    if record['phase'] in ('returned', 'failed', 'unknown'):
                        if record.get('traceback'):
                            print(record['traceback'])
                        return rows[0]['execution_id']
                except FileNotFoundError:
                    pass
            time.sleep(.025)
        self.fail('execution did not finish')

    def test_plan_approval_and_execution_preview_launch_nothing(self):
        ref = self.plan(approve=False)
        self.assertIn('已批准的当前计划', self.interact(self.preview(ref), task=True))
        self.assert_zero()
        self.assertIn('｜已批准', self.interact(f'批准计划 {ref}'))
        self.assert_zero()
        self.assertIn('/task confirm', self.interact(self.preview(ref), task=True))
        code = self.pending_code()
        self.interact(f'确认操作 {code}')  # Existing conversation controls cannot claim this approval.
        self.interact(f'确认操作 {code}', '/task confirm 00000000', task=True)
        self.assert_zero()
        self.assertEqual(code, self.pending_code())

    def test_confirmation_is_one_start_and_result_is_queryable_after_restart(self):
        ref = self.plan()
        self.interact(self.preview(ref), task=True)
        code = self.pending_code()
        execution = []
        def observe():
            execution.append(self.wait_for_terminal())
            return [f'/task status {execution[0]}', f'/task result {execution[0]}']
        out = self.interact(f'/task confirm {code}', observe, task=True)
        self.assertIn('"phase": "returned"', out)
        self.assertIn('"exit_code": 0', out)
        self.assertIn('"path": "app.py"', out)
        self.assertIn('"phase": "returned"', self.interact(f'/task confirm {code}', task=True))
        self.assertEqual(1, len(self.executions()))
        self.assertEqual(1, len(self.executor.calls))
        self.assertIn('让 VALUE 等于 1', self.executor.calls[0][1])
        self.assertEqual(self.base, (self.root / 'app.py').read_bytes())
        self.assertEqual('VALUE = 1', (self.tree / 'app.py').read_text().strip())

    def test_unknown_does_not_replay_after_restart(self):
        self.executor.mode = 'crash'
        ref = self.plan()
        self.interact(self.preview(ref), task=True)
        code = self.pending_code()
        self.interact(f'/task confirm {code}', lambda: [f'/task status {self.wait_for_terminal()}'], task=True)
        out = self.interact(f'/task confirm {code}', self.preview(ref), task=True)
        self.assertIn('"phase": "unknown"', out)
        self.assertIn('never replay', out)
        self.assertEqual('unknown', self.executions()[0]['status'])
        self.assertEqual(1, len(self.executions()))
        self.assertEqual(1, len(self.executor.calls))

    def test_wrong_plan_version_project_and_pending_code_do_not_start(self):
        ref = self.plan()
        self.assertIn('已批准的当前计划', self.interact(self.preview(ref.split()[0]+' v2'), task=True))
        self.interact(self.preview(ref), task=True)
        code = self.pending_code()
        original_sid = self.sid
        self.sid += '9'
        self.binding.write_text(json.dumps(dict(windows_sid=self.sid, user_ref=self.user)))
        self.interact('查看当前会话')  # Establish a different CLI session for the same user and project.
        self.assertIn('no matching pending execution approval', self.interact(f'/task confirm {code}', task=True))
        self.assert_zero()
        self.sid = original_sid
        self.binding.write_text(json.dumps(dict(windows_sid=self.sid, user_ref=self.user)))
        other = ScopeStore(self.db).create(self.user, 'Other fixture project').project_id
        ScopeStore(self.db).select(self.user, other)
        self.interact(f'/task confirm {code}', task=True)
        self.assert_zero()

    def test_desktop_rejects_real_confirmation_before_preflight(self):
        ref = self.plan()
        self.interact(self.preview(ref), task=True, real=True)
        code = self.pending_code()
        with patch.dict(os.environ, {CodexProcessExecutor.desktop_markers[0]: 'fixture'}):
            self.assertIn('Desktop environment', self.interact(f'/task confirm {code}', task=True, real=True))
        self.assert_zero()
        self.assertEqual(code, self.pending_code())

    def test_claude_plan_bound_entry_and_repeat_confirmation(self):
        ref = self.plan()
        self.db.execute('DELETE FROM agent_handoffs')  # New Task without a prior executor binding.
        options = dict(task=True, real=True, executor='claude-code')
        self.assertIn('已批准的当前计划', self.interact(self.preview(ref.split()[0]+' v2'), **options))
        preview = self.interact(self.preview(ref), **options)
        self.assertIn('执行器：Claude Code 2.1.331', preview)
        self.assert_zero()
        code = self.pending_code()
        confirm = f'/task confirm {code}'
        self.assertIn('executor differs', self.interact(confirm, task=True, real=True))
        self.assert_zero()
        monitor = codex_cli._run_monitored
        launches = []
        def fake_process(argv, prompt, *args, **kwargs):
            if argv[0] == sys.executable:
                return monitor(argv, prompt, *args, **kwargs)
            self.assertEqual(ClaudeCodeProcessExecutor.executable, argv[0])
            self.assertEqual('claude_code', kwargs['executor'])
            self.assertEqual(str(self.tree), kwargs['cwd'])
            self.assertIn('让 VALUE 等于 1', prompt)
            self.assertTrue(kwargs['active']())
            launches.append(argv)
            (self.tree / 'app.py').write_text('VALUE = 1\n')
            kwargs['stdout'].write(b'Fake Claude result')
            return 0
        with (patch.object(ClaudeCodeProcessExecutor, 'preflight', return_value={}),
              patch.object(codex_cli, '_run_monitored', side_effect=fake_process)):
            out = self.interact(confirm, lambda: [f'/task result {self.wait_for_terminal()}'], **options)
            self.assertIn('"exit_code": 0', out)
            self.assertIn('"path": "app.py"', out)
            self.assertIn('"source": "Claude Code account"', out)
            self.assertRegex(out, r'"evidence_id": "[0-9a-f]{32}"')
            self.assertIn('"phase": "returned"', self.interact(confirm, **options))
            self.assertEqual(1, len(launches))
        self.assertEqual(1, len(self.executions()))
        self.assertEqual(self.base, (self.root / 'app.py').read_bytes())

    def test_claude_unknown_does_not_fall_back_or_replay(self):
        ref = self.plan()
        self.db.execute('DELETE FROM agent_handoffs')
        options = dict(task=True, real=True, executor='claude-code')
        self.interact(self.preview(ref), **options)
        confirm = f'/task confirm {self.pending_code()}'
        self.executor.mode = 'crash'
        with patch.object(ClaudeCodeProcessExecutor, 'run', side_effect=self.executor.run) as fake:
            self.interact(confirm, lambda: [f'/task status {self.wait_for_terminal()}'], **options)
            self.assertIn('"phase": "unknown"', self.interact(confirm, **options))
            fake.assert_called_once()
        self.assertEqual(1, len(self.executions()))
