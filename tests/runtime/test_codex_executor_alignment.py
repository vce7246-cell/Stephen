"""Pinned CLI and launch context, temporary files and simulated processes only."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from runtime.router import task_execution as module


class ExecutorAlignmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.exe = self.root / 'codex.exe'
        self.exe.write_bytes(b'synthetic executable; never run')
        self.executor = module.CodexProcessExecutor()
        self.executor.executable = str(self.exe)
        self.executor.expected_sha256 = hashlib.sha256(self.exe.read_bytes()).hexdigest()
        self.identity = self.enter(patch.object(module.CodexProcessExecutor, '_windows_identity',
            return_value={'sid': 'S-1-5-21-synthetic', 'is_admin': False}, create=True))
        self.version = self.enter(patch.object(module.subprocess, 'run',
            return_value=SimpleNamespace(returncode=0, stdout='codex-cli 0.163.0\n', stderr='')))
        self.enter(patch.object(os, 'environ', {'PATH': 'synthetic-path'}))

    def enter(self, context):
        value = context.start()
        self.addCleanup(context.stop)
        return value

    def argv(self):
        return [str(self.exe), '-c', 'approval_policy="never"',
                '-c', 'sandbox_workspace_write.network_access=false',
                '-c', 'sandbox_workspace_write.writable_roots=[]',
                'exec', '--model', 'reviewed-model', '--ephemeral', '--sandbox', 'workspace-write',
                '--cd', str(self.root), '--output-last-message', str(self.root/'report.txt'), '-']

    def run_adapter(self, **overrides):
        def monitored(argv, prompt, *args, **kwargs):
            self.observed = (list(argv), dict(kwargs))
            if kwargs.get('launch_observer'):
                kwargs['launch_observer'](argv, dict(os.environ))
            return 0
        args = dict(db_file='synthetic.db', user_ref='user', project_id='project',
                    handoff_id='handoff', timeout=600, active=lambda: True)
        args.update(overrides)
        with (self.root/'stdout.log').open('w') as stdout, (self.root/'stderr.log').open('w') as stderr:
            with patch.object(module.codex_cli, '_run_monitored', side_effect=monitored) as dispatch:
                result = self.executor.run(self.argv(), 'synthetic prompt', stdout=stdout, stderr=stderr, **args)
        self.assertEqual(1, dispatch.call_count)
        return result

    def test_default_is_reviewed_npm_binary_not_path_lookup(self):
        executor = module.CodexProcessExecutor()
        self.assertIn('codex-win32-x64', str(executor.executable))
        self.assertNotIn('WindowsApps', str(executor.executable))
        self.assertEqual('2692c8c7bb2cf8b0aefe638741fc90236f4b824c59578ce84994f9de58200993', executor.expected_sha256)

    def test_preflight_checks_exact_hash_and_version_without_model(self):
        receipt = self.executor.preflight()
        self.assertEqual('0.163.0', receipt['version'])
        self.assertEqual(self.executor.expected_sha256, receipt['sha256'])
        self.assertEqual([str(self.exe), '--version'], self.version.call_args.args[0])

    def test_changed_binary_rejected_before_version_command(self):
        self.exe.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'digest'):
            self.executor.preflight()
        with patch.object(module, 'resolve_execution_model') as models:
            with self.assertRaisesRegex(ValueError, 'digest'):
                self.executor.resolve_model()
        models.assert_not_called()
        self.version.assert_not_called()

    def test_missing_binary_rejected(self):
        self.exe.unlink()
        with self.assertRaises(ValueError):
            self.executor.preflight()

    def test_different_version_rejected(self):
        self.version.return_value.stdout = 'codex-cli 0.169.0-alpha.11.1\n'
        with self.assertRaisesRegex(ValueError, 'version'):
            self.executor.preflight()

    def test_version_failure_rejected(self):
        self.version.return_value.returncode = 2
        with self.assertRaises(ValueError):
            self.executor.preflight()

    def test_version_timeout_not_retried(self):
        self.version.side_effect = subprocess.TimeoutExpired('synthetic', 10)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.executor.preflight()
        self.assertEqual(1, self.version.call_count)

    def test_desktop_markers_rejected_not_silently_cleaned(self):
        for name in ('CODEX_WINDOWS_REGISTERED_CORE', 'CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY', 'CODEX_APP_RUNTIME_CLI_PATH'):
            with self.subTest(name=name), patch.dict(os.environ, {name: 'synthetic-marker'}):
                with self.assertRaisesRegex(ValueError, 'Desktop'):
                    self.executor.preflight()
                self.assertEqual('synthetic-marker', os.environ[name])
        self.version.assert_not_called()

    def test_admin_rejected(self):
        self.identity.return_value['is_admin'] = True
        with self.assertRaisesRegex(ValueError, 'administrator'):
            self.executor.preflight()

    def test_changed_executable_in_argv_is_rejected(self):
        argv = self.argv()
        argv[0] = 'another-codex.exe'
        with patch.object(module.codex_cli, '_run_monitored') as launch:
            with self.assertRaises(ValueError):
                self.executor.run(argv, 'synthetic', stdout=None, stderr=None)
        launch.assert_not_called()

    def test_read_only_or_unrestricted_sandbox_cannot_replace_workspace(self):
        for mode in ['read-only', 'danger-full-access']:
            argv = self.argv()
            argv[argv.index('--sandbox')+1] = mode
            with patch.object(module.codex_cli, '_run_monitored') as launch:
                with self.assertRaises(ValueError):
                    self.executor.run(argv, 'synthetic', stdout=None, stderr=None)
            launch.assert_not_called()

    def test_no_markers_is_not_claimed_as_start_menu_proof(self):
        receipt = self.executor.preflight()
        self.assertEqual('not independently verified', receipt['terminal_origin'])
        self.assertEqual('S-1-5-21-synthetic', receipt['windows_identity']['sid'])

    def test_mcp_and_workspace_parameters_and_timeout_preserved(self):
        self.run_adapter()
        argv, options = self.observed
        self.assertEqual(str(self.exe), argv[0])
        self.assertIn('mcp_servers.node_repl.enabled=false', argv)
        self.assertIn('sandbox_workspace_write.network_access=false', argv)
        self.assertEqual('workspace-write', argv[argv.index('--sandbox')+1])
        self.assertEqual(str(self.root), argv[argv.index('--cd')+1])
        self.assertEqual(600, options['timeout'])
        self.assertTrue(options['active']())

    def test_missing_preview_model_cannot_launch_with_account_default(self):
        argv = self.argv()
        index = argv.index('--model')
        del argv[index:index + 2]
        with patch.object(module.codex_cli, '_run_monitored') as launch:
            with self.assertRaisesRegex(ValueError, '执行模型'):
                self.executor.run(argv, 'synthetic', stdout=None, stderr=None)
        launch.assert_not_called()

    def test_launch_audit_has_actual_argv_identity_and_permissions(self):
        self.run_adapter()
        record = json.loads((self.root/'launch-context.json').read_text(encoding='utf-8'))
        self.assertEqual(self.observed[0], record['argv'])
        self.assertEqual('before_popen', record['phase'])
        self.assertEqual('user', record['user_ref'])
        self.assertEqual('S-1-5-21-synthetic', record['windows_identity']['sid'])
        self.assertEqual('UNVERIFIED', record['loopback_isolation'])
        self.assertEqual('host process; outside Codex sandbox', record['runtime_unittest_boundary'])
        self.assertNotIn('prompt', record)

    def test_record_does_not_expose_arbitrary_environment_values(self):
        with patch.dict(os.environ, {'SYNTHETIC_SECRET': 'not-a-real-secret'}):
            self.run_adapter()
        self.assertNotIn('not-a-real-secret', (self.root/'launch-context.json').read_text())

    def test_actual_launch_environment_rechecked(self):
        original = self.executor.preflight
        def preflight(*args, **kwargs):
            value = original(*args, **kwargs)
            os.environ['CODEX_WINDOWS_REGISTERED_CORE'] = 'synthetic'
            return value
        with patch.object(self.executor, 'preflight', side_effect=preflight):
            with self.assertRaisesRegex(ValueError, 'Desktop'):
                self.run_adapter()

    def test_no_global_environment_modification(self):
        before = dict(os.environ)
        self.run_adapter()
        self.assertEqual(before, dict(os.environ))

    def test_other_executable_is_rejected_before_dispatch(self):
        argv = self.argv()
        argv[0] = 'different-codex.exe'
        with patch.object(module.codex_cli, '_run_monitored') as dispatch:
            with self.assertRaises(ValueError):
                self.executor.run(argv, 'synthetic', stdout=None, stderr=None)
        dispatch.assert_not_called()

    def test_missing_working_directory_is_rejected_before_dispatch(self):
        argv = self.argv()
        position = argv.index('--cd')
        del argv[position:position+2]
        with patch.object(module.codex_cli, '_run_monitored') as dispatch:
            with self.assertRaises(ValueError):
                self.executor.run(argv, 'synthetic', stdout=None, stderr=None)
        dispatch.assert_not_called()

    def test_existing_launch_receipt_is_not_overwritten(self):
        (self.root/'launch-context.json').write_text('preserve')
        with self.assertRaises(FileExistsError):
            self.run_adapter()
        self.assertEqual('preserve', (self.root/'launch-context.json').read_text())


class ApprovalEnvironmentTests(unittest.TestCase):
    def test_bad_environment_does_not_consume_approval(self):
        from tests.runtime import test_codex_task_execution as fixtures
        fixture = fixtures.CodexTaskExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        real = module.CodexProcessExecutor()
        service = module.CodexTaskExecution(fixture.db, real)
        with (patch.object(real, 'preflight', return_value={}),
              patch.object(real, 'resolve_model', return_value='reviewed-model')):
            service.preview(fixture.f.user, fixture.session, fixture.f.task.task_id,
                fixture.root, fixture.tree, files=['app.py'], tests=['test_app'], timeout=600)
        before = dict(fixture.db.execute('SELECT * FROM natural_control_approvals').fetchone())
        with (patch.object(real, 'preflight', side_effect=ValueError('Desktop environment')),
              patch.object(real, 'resolve_model', return_value='reviewed-model')):
            with patch.object(module.codex_cli, 'execute', side_effect=AssertionError('real dispatch forbidden')):
                with self.assertRaisesRegex(ValueError, 'Desktop'):
                    service.confirm(fixture.f.user, fixture.session)
        self.assertEqual(before, dict(fixture.db.execute('SELECT * FROM natural_control_approvals').fetchone()))
        self.assertFalse(fixture.tree.exists())
        self.assertEqual(0, fixture.db.execute('SELECT COUNT(*) FROM codex_executions').fetchone()[0])

    def test_preview_binds_model_to_confirmation_launch_and_evidence(self):
        from tests.runtime import test_codex_task_execution as fixtures
        fixture = fixtures.CodexTaskExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        real = module.CodexProcessExecutor()
        service = module.CodexTaskExecution(fixture.db, real)

        def monitored(argv, prompt, *args, **kwargs):
            self.assertEqual(['--model', 'reviewed-model'], argv[argv.index('exec') + 1:argv.index('exec') + 3])
            kwargs['launch_observer'](argv, {})
            (fixture.tree / 'app.py').write_text('VALUE = 1\n', encoding='utf-8')
            Path(argv[argv.index('--output-last-message') + 1]).write_text('done', encoding='utf-8')
            return 0

        with (patch.object(real, 'preflight', return_value={}),
              patch.object(real, '_environment', return_value={}),
              patch.object(real, 'resolve_model', return_value='reviewed-model') as select,
              patch.object(module.codex_cli, '_run_monitored', side_effect=monitored) as launch):
            user = fixture.f.user
            preview = service.preview(user, fixture.session, fixture.f.task.task_id, fixture.root,
                                      fixture.tree, files=['app.py'], tests=['test_app'])
            self.assertIn('执行模型：reviewed-model', preview['text'])
            command = fixture.db.execute('SELECT command FROM natural_control_approvals').fetchone()[0]
            data = json.loads(command.split('：', 1)[1])
            self.assertEqual('reviewed-model', data.pop('execution_model'))
            with self.assertRaisesRegex(ValueError, '重新创建执行预览'):
                service.check_executor(data)
            select.return_value = 'different-model'
            with self.assertRaisesRegex(ValueError, '重新创建执行预览'):
                service.confirm(user, fixture.session, preview['code'])
            launch.assert_not_called()
            self.assertFalse(fixture.tree.exists())
            self.assertEqual('pending', fixture.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
            select.return_value = 'reviewed-model'
            result = service.confirm(user, fixture.session, preview['code'])
        self.assertEqual('returned', result['status'])
        self.assertEqual('reviewed-model', result['execution_model'])
        self.assertEqual(0, result['tests'][0]['exit_code'])
        receipt = Path(result['stdout_path']).parent / 'launch-context.json'
        launch_context = json.loads(receipt.read_text(encoding='utf-8'))
        self.assertEqual('reviewed-model', launch_context['execution_model'])
        self.assertEqual('reviewed-model', launch_context['argv'][launch_context['argv'].index('--model') + 1])

    def test_result_differentiates_host_unittest_boundary(self):
        from tests.runtime import test_codex_task_execution as fixtures
        fixture = fixtures.CodexTaskExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.preview()
        result = fixture.confirm()
        self.assertEqual('host process; outside Codex sandbox', result['runtime_unittest_boundary'])
        self.assertEqual('UNVERIFIED', result['loopback_isolation'])


class LaunchObserverTests(unittest.TestCase):
    def invoke(self, observer, *, active=lambda: True):
        kernel = Mock()
        kernel.AssignProcessToJobObject.return_value = True
        process = Mock()
        process._handle, process.returncode = 123, 0
        process.poll.return_value = 0
        with patch.object(module.codex_cli, '_windows_job', return_value=(kernel, 77)), \
             patch.object(module.codex_cli, '_handoff_active', return_value=True), \
             patch.object(module.codex_cli, '_job_popen', return_value=process) as spawn, \
             patch.object(module.codex_cli.subprocess, 'Popen',
                          side_effect=AssertionError('unbound process launch forbidden')) as unbound:
            self.spawn, self.kernel, self.unbound = spawn, kernel, unbound
            return module.codex_cli._run_monitored(['synthetic-process'], 'input',
                'synthetic.db', 'user', 'project', 'handoff', active=active,
                launch_observer=observer, timeout=600)

    def test_observer_sees_environment_that_is_passed_to_popen(self):
        seen = []
        self.assertEqual(0, self.invoke(lambda argv, env: seen.append((list(argv), dict(env)))))
        self.assertEqual(self.spawn.call_args.kwargs['env'], seen[0][1])
        self.assertEqual(((self.kernel, 77), seen[0][0]), self.spawn.call_args.args)
        self.assertEqual(['synthetic-process'], seen[0][0])
        self.kernel.AssignProcessToJobObject.assert_not_called()
        self.unbound.assert_not_called()
        self.kernel.TerminateJobObject.assert_called_once_with(77, 1)
        self.kernel.CloseHandle.assert_called_once_with(77)

    def test_observer_failure_does_not_start_process(self):
        def reject(*args):
            raise ValueError('synthetic environment changed')
        with self.assertRaisesRegex(ValueError, 'environment changed'):
            self.invoke(reject)
        self.spawn.assert_not_called()
        self.unbound.assert_not_called()
        self.kernel.CloseHandle.assert_called_once_with(77)

    def test_authority_is_checked_after_observer(self):
        state = [True]
        def observer(*args):
            state[0] = False
        self.assertIsNone(self.invoke(observer, active=lambda: state[0]))
        self.spawn.assert_not_called()
        self.unbound.assert_not_called()
