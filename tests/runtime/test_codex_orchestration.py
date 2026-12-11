"""Internal orchestration in temporary repositories; real coding agents are forbidden."""
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import subprocess
import threading
import time
import unittest
from unittest.mock import Mock, patch

from runtime.database.connection import connect
from runtime.scope.store import ScopeStore
from tests.runtime import test_codex_task_execution as fixtures


class ObservedProcess:
    def __init__(self):
        self.code = None

    def poll(self):
        return self.code


class ControlledExecutor(fixtures.MockExecutor):
    is_mock = True

    def __init__(self, mode='success', hold=False):
        super().__init__(mode)
        self.entered = threading.Event()
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self.process = ObservedProcess()
        self.thread_id = None

    def run(self, argv, prompt, *, stdout, stderr, **context):
        self.thread_id = threading.get_ident()
        context['on_process'](self.process)
        self.entered.set()
        while not self.release.wait(.01):
            if not context['active']():
                self.calls.append((argv, prompt, context))
                self.process.code = -15
                return fixtures.SimpleNamespace(returncode=None, reason='cancelled')
        try:
            result = super().run(argv, prompt, stdout=stdout, stderr=stderr, **context)
            self.process.code = result.returncode if result.returncode is not None else -1
            return result
        finally:
            if self.mode in ('crash', 'timeout'):
                self.process.code = -1


class CodexOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.CodexTaskExecutionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        original = subprocess.Popen

        def guarded(argv, *args, **kwargs):
            command = argv if isinstance(argv, (list, tuple)) else [argv]
            name = Path(str(command[0])).name.lower()
            if 'codex' in name or kwargs.get('shell'):
                raise AssertionError('REAL CODEX / SHELL FORBIDDEN IN TESTS')
            return original(argv, *args, **kwargs)

        self.addCleanup(patch.stopall)
        patch('subprocess.Popen', side_effect=guarded).start()
        self.executor = ControlledExecutor()
        self.f.service.executor = self.executor
        self.preview = self.f.preview()
        self.module = importlib.import_module('runtime.router.orchestration')
        self.service = self.module.CodexOrchestrationService(self.f.f.db_path, self.executor)
        self.addCleanup(self.service.close)

    def submit(self, **changes):
        return self.service.submit(changes.get('user', self.f.f.user),
                                   changes.get('session', self.f.session),
                                   changes.get('code', self.preview['code']))

    def status(self, job):
        return self.service.get_status(self.f.f.user, self.f.session, job['execution_id'])

    def wait(self, job):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            state = self.status(job)
            if state['phase'] not in ('starting', 'running', 'verifying'):
                if state['phase'] == 'unknown':
                    try: state['diagnostic_result'] = self.service.collect_result(self.f.f.user, self.f.session, job['execution_id'])
                    except (ValueError, OSError): pass
                return state
            time.sleep(.02)
        self.fail('orchestration did not finish')

    def test_submit_reserves_before_worker_and_returns_without_waiting(self):
        self.executor.release.clear()
        started = time.monotonic()
        job = self.submit()
        self.assertLess(time.monotonic() - started, 3)
        row = self.f.db.execute('SELECT * FROM codex_executions').fetchone()
        self.assertEqual(job['execution_id'], row['execution_id'])
        self.assertEqual('consumed', self.f.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
        self.assertTrue(self.executor.entered.wait(5))
        self.assertEqual('running', self.status(job)['phase'])
        self.executor.release.set()
        state = self.wait(job)
        self.assertEqual('returned', state['phase'], state)

    def test_result_reuses_artifacts_evidence_and_independent_tests(self):
        job = self.submit()
        self.assertEqual('returned', self.wait(job)['phase'])
        result = self.service.collect_result(self.f.f.user, self.f.session, job['execution_id'])
        self.assertEqual(0, result['tests'][0]['exit_code'])
        self.assertEqual('runtime', result['tests'][0]['source'])
        self.assertTrue(Path(result['diff_path']).exists())
        self.assertEqual(1, self.f.db.execute('SELECT COUNT(*) FROM agent_artifacts').fetchone()[0])
        self.assertEqual(1, self.f.db.execute('SELECT COUNT(*) FROM goal_progress_evidence').fetchone()[0])
        self.assertEqual('planned', self.f.db.execute('SELECT status FROM personal_goal_tasks').fetchone()[0])
        self.assertEqual('confirmed', self.f.db.execute('SELECT status FROM personal_goals').fetchone()[0])
        self.assertEqual(self.f.original, self.f.original_state())

    def test_duplicate_confirmation_returns_original_execution(self):
        job = self.submit()
        self.wait(job)
        other = self.submit()
        self.assertEqual(job['execution_id'], other['execution_id'])
        self.assertEqual(1, len(self.executor.calls))
        self.assertEqual(1, self.f.db.execute('SELECT COUNT(*) FROM codex_executions').fetchone()[0])

    def test_concurrent_submit_uses_one_reservation(self):
        self.executor.release.clear()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = list(pool.map(lambda _: self.submit(), range(2)))
        self.assertEqual(jobs[0]['execution_id'], jobs[1]['execution_id'])
        self.executor.release.set()
        self.wait(jobs[0])
        self.assertEqual(1, len(self.executor.calls))

    def test_expired_approval_rejected_before_reservation(self):
        self.f.db.execute('UPDATE natural_control_approvals SET expires_at=?',
                          ((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),))
        with self.assertRaises(ValueError): self.submit()
        self.assertEqual(0, self.f.db.execute('SELECT COUNT(*) FROM codex_executions').fetchone()[0])

    def test_wrong_user_and_session_rejected(self):
        for change in ({'user': 'other'}, {'session': 'other-session'}, {'code': '12345678'}):
            with self.subTest(change=change), self.assertRaises(ValueError): self.submit(**change)
        self.assertEqual([], self.executor.calls)

    def test_changed_project_rejected(self):
        ScopeStore(self.f.db).select(self.f.f.user, None)
        with self.assertRaises(ValueError): self.submit()

    def test_changed_task_version_rejected(self):
        self.f.db.execute("UPDATE personal_goal_tasks SET updated_at='changed'")
        with self.assertRaises(ValueError): self.submit()

    def test_stop_only_reports_cancelled_after_observed_exit(self):
        self.executor.release.clear()
        job = self.submit()
        self.assertTrue(self.executor.entered.wait(5))
        stopped = self.service.stop(self.f.f.user, self.f.session, job['execution_id'])
        self.assertTrue(stopped['stop_requested'])
        state = self.wait(job)
        self.assertEqual('cancelled', state['phase'])
        self.assertIsNotNone(self.executor.process.poll())
        self.assertEqual(0, self.f.db.execute('SELECT COUNT(*) FROM agent_artifacts').fetchone()[0])

    def test_queries_and_stop_are_bound_to_original_session(self):
        job = self.submit()
        for method in (self.service.get_status, self.service.stop, self.service.collect_result):
            with self.assertRaises(ValueError): method(self.f.f.user, 'other-session', job['execution_id'])
            with self.assertRaises(ValueError): method('other', self.f.session, job['execution_id'])

    def test_failed_process_preserves_exit_code(self):
        self.executor.mode = 'failure'
        job = self.submit()
        self.assertEqual('failed', self.wait(job)['phase'])
        self.assertEqual(7, self.service.collect_result(self.f.f.user, self.f.session, job['execution_id'])['exit_code'])

    def test_exception_is_unknown_without_replay(self):
        self.executor.mode = 'crash'
        job = self.submit()
        self.assertEqual('unknown', self.wait(job)['phase'])
        self.assertEqual(job['execution_id'], self.submit()['execution_id'])
        self.assertEqual(1, len(self.executor.calls))

    def test_timeout_is_not_success(self):
        self.executor.mode = 'timeout'
        job = self.submit()
        self.assertEqual('timeout', self.wait(job)['phase'])
        self.assertEqual(1, len(self.executor.calls))

    def test_independent_test_failure_cannot_look_successful(self):
        self.executor.mode = 'test_failure'
        job = self.submit()
        self.assertEqual('failed', self.wait(job)['phase'])
        result = self.service.collect_result(self.f.f.user, self.f.session, job['execution_id'])
        self.assertNotEqual(0, result['tests'][0]['exit_code'])

    def test_scope_collection_failure_does_not_create_artifact(self):
        self.executor.mode = 'scope'
        job = self.submit()
        self.assertEqual('unknown', self.wait(job)['phase'])
        self.assertEqual(0, self.f.db.execute('SELECT COUNT(*) FROM agent_artifacts').fetchone()[0])

    def test_worker_has_own_connection_and_no_long_writer_lock(self):
        self.executor.release.clear()
        job = self.submit()
        self.assertTrue(self.executor.entered.wait(5))
        self.assertNotEqual(threading.get_ident(), self.executor.thread_id)
        with connect(self.f.f.db_path) as db:
            db.execute('BEGIN IMMEDIATE')
            db.rollback()
        self.executor.release.set()
        self.assertEqual('returned', self.wait(job)['phase'])

    def test_result_file_tampering_is_rejected(self):
        job = self.submit()
        self.wait(job)
        result = self.service.collect_result(self.f.f.user, self.f.session, job['execution_id'])
        (Path(result['diff_path']).parent/'result.json').write_text('{}')
        with self.assertRaises(ValueError): self.service.collect_result(self.f.f.user, self.f.session, job['execution_id'])

    def test_default_and_real_executor_cannot_be_constructed_here(self):
        from runtime.router.task_execution import CodexProcessExecutor
        with self.assertRaises((TypeError, ValueError)):
            self.module.CodexOrchestrationService(self.f.f.db_path)
        with self.assertRaises(ValueError):
            self.module.CodexOrchestrationService(self.f.f.db_path, CodexProcessExecutor())

    def test_reopen_does_not_replay_finished_job(self):
        job = self.submit()
        self.wait(job)
        with self.module.CodexOrchestrationService(self.f.f.db_path, self.executor) as other:
            self.assertEqual('returned', other.get_status(self.f.f.user, self.f.session, job['execution_id'])['phase'])
            self.assertEqual(job['execution_id'], other.submit(self.f.f.user, self.f.session, self.preview['code'])['execution_id'])
        self.assertEqual(1, len(self.executor.calls))

    def test_externally_owned_transaction_cannot_admit_job(self):
        # The orchestration service takes a path, never the caller's connection.
        with self.assertRaises((TypeError, ValueError)):
            self.module.CodexOrchestrationService(self.f.db, self.executor)

    def test_pending_is_approval_not_a_running_execution(self):
        state = self.service.get_status(self.f.f.user, self.f.session)
        self.assertEqual('pending', state['phase'])
        self.assertIsNone(state['execution_id'])

    def test_persistent_launch_marker_does_not_poison_running_owner(self):
        from runtime.router.codex_cli import _execute_reserved
        self.executor.release.clear()
        job = self.submit()
        self.assertTrue(self.executor.entered.wait(5))
        with connect(self.f.f.db_path) as db:
            def forbidden(*args, **kwargs): self.fail('duplicate runner called')
            self.assertEqual('running', _execute_reserved(db, self.f.f.user, job['execution_id'],
                                                         runner=forbidden, executable='synthetic-codex'))
            self.assertIsNone(db.execute('SELECT finished_at FROM codex_executions').fetchone()[0])
        self.executor.release.set()
        self.assertEqual('returned', self.wait(job)['phase'])

    def test_failing_reservation_audit_rolls_back_claim_and_execution(self):
        with patch.object(self.service, '_write', side_effect=OSError('synthetic journal failure')):
            with self.assertRaises(OSError): self.submit()
        self.assertEqual('pending', self.f.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
        self.assertEqual(0, self.f.db.execute('SELECT COUNT(*) FROM codex_executions').fetchone()[0])
        self.assertEqual([], self.executor.calls)

    def test_scheduling_failure_is_durable_unknown_not_replayed(self):
        with patch.object(self.service.pool, 'submit', side_effect=RuntimeError('synthetic shutdown')):
            with self.assertRaises(RuntimeError): self.submit()
        self.assertEqual('unknown', self.f.db.execute('SELECT status FROM codex_executions').fetchone()[0])
        self.assertEqual('unknown', self.submit()['phase'])
        self.assertEqual([], self.executor.calls)

    def test_file_change_after_execution_is_not_accepted(self):
        job = self.submit()
        self.wait(job)
        (self.f.tree/'app.py').write_text('CHANGED = True\n')
        with self.assertRaises(ValueError):
            self.service.collect_result(self.f.f.user, self.f.session, job['execution_id'])

    def test_collection_exception_does_not_manufacture_artifact(self):
        from runtime.router.task_execution import CodexTaskExecution
        with patch.object(CodexTaskExecution, '_capture', side_effect=ValueError('synthetic collection error')):
            job = self.submit()
            self.assertEqual('unknown', self.wait(job)['phase'])
        self.assertEqual(0, self.f.db.execute('SELECT COUNT(*) FROM agent_artifacts').fetchone()[0])

    def test_terminal_status_survives_service_close(self):
        job = self.submit()
        self.assertEqual('returned', self.wait(job)['phase'])
        self.service.close()
        with self.module.CodexOrchestrationService(self.f.f.db_path, self.executor) as other:
            state = other.get_status(self.f.f.user, self.f.session, job['execution_id'])
            self.assertEqual('returned', state['phase'])
            self.assertEqual(job['execution_id'], other.submit(self.f.f.user, self.f.session, self.preview['code'])['execution_id'])
        self.assertEqual(1, len(self.executor.calls))

    def test_concurrent_polling_does_not_change_execution_result(self):
        self.executor.release.clear()
        job = self.submit()
        self.assertTrue(self.executor.entered.wait(5))
        def poll(_):
            for _ in range(30): self.status(job)
        with ThreadPoolExecutor(max_workers=4) as pool:
            readers = [pool.submit(poll, i) for i in range(4)]
            self.executor.release.set()
            for reader in readers: reader.result(timeout=15)
        state = self.wait(job)
        self.assertEqual('returned', state['phase'], state)

    def test_verification_process_is_observed_and_can_be_stopped(self):
        test = self.f.root/'test_app.py'
        test.write_text('import unittest,time\nclass Check(unittest.TestCase):\n def test_slow(self): time.sleep(5)\n')
        subprocess.run(['git','-C',str(self.f.root),'add','test_app.py'],check=True,capture_output=True)
        subprocess.run(['git','-C',str(self.f.root),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid',
                        'commit','-qm','slow isolated verification'],check=True,capture_output=True)
        self.preview = self.f.preview()
        job = self.submit()
        deadline = time.monotonic()+10
        while time.monotonic()<deadline:
            state=self.status(job)
            if state['phase']=='verifying' and state['process_alive']:break
            time.sleep(.01)
        else:self.fail('verification process was not observed')
        self.service.stop(self.f.f.user,self.f.session,job['execution_id'])
        self.assertEqual('cancelled',self.wait(job)['phase'])
        result=self.service.collect_result(self.f.f.user,self.f.session,job['execution_id'])
        self.assertIsNone(result['tests'][0]['exit_code'])
        self.assertEqual('unknown',result['tests'][0]['outcome'])
        self.assertEqual(0,self.f.db.execute('SELECT COUNT(*) FROM agent_artifacts').fetchone()[0])

    def test_missing_artifact_registration_is_not_success(self):
        with patch('runtime.router.task_execution.AgentArtifactStore.register', return_value=None):
            job = self.submit()
            self.assertEqual('unknown', self.wait(job)['phase'])
        self.assertEqual(0, self.f.db.execute('SELECT COUNT(*) FROM agent_artifacts').fetchone()[0])

    def test_mock_flag_cannot_enable_real_process_adapter(self):
        from runtime.router.task_execution import CodexProcessExecutor
        adapter = CodexProcessExecutor()
        adapter.is_mock = True
        with self.assertRaises(ValueError):
            self.module.CodexOrchestrationService(self.f.f.db_path, adapter)

    def test_abrupt_worker_exit_keeps_unknown_and_traceback(self):
        from runtime.router.task_execution import CodexTaskExecution
        with patch.object(CodexTaskExecution, 'run_reserved', side_effect=SystemExit(77)):
            job = self.submit()
            self.assertEqual('unknown', self.wait(job)['phase'])
        self.assertEqual('unknown', self.f.db.execute('SELECT status FROM codex_executions').fetchone()[0])
        record=json.loads(self.service._file(job['execution_id']).read_text(encoding='utf-8'))
        self.assertIn('SystemExit', record['traceback'])
        self.assertEqual(job['execution_id'], self.submit()['execution_id'])
        self.assertEqual([],self.executor.calls)

    def test_unobserved_process_exit_cannot_be_reported_cancelled(self):
        original=self.executor.run
        def uncertain(*args,**kwargs):
            result=original(*args,**kwargs)
            self.executor.process.code=None
            return result
        with patch.object(self.executor,'run',side_effect=uncertain):
            job=self.submit()
            self.assertEqual('unknown',self.wait(job)['phase'])
        self.assertEqual('unknown',self.service.stop(self.f.f.user,self.f.session,job['execution_id'])['phase'])
        self.assertEqual(0,self.f.db.execute('SELECT COUNT(*) FROM agent_artifacts').fetchone()[0])

    def test_losing_admission_race_observes_committed_original(self):
        from runtime.router.task_execution import CodexTaskExecution
        other=self.module.CodexOrchestrationService(self.f.f.db_path,self.executor)
        self.addCleanup(other.close)
        self.executor.release.clear()
        original=CodexTaskExecution.reserve
        nested=False
        def race(instance,*args,**kwargs):
            nonlocal nested
            if nested:return original(instance,*args,**kwargs)
            nested=True
            other.submit(self.f.f.user,self.f.session,self.preview['code'])
            raise ValueError('another connection consumed the same approval')
        with patch.object(CodexTaskExecution,'reserve',race):job=self.submit()
        self.assertTrue(self.executor.entered.wait(5))
        self.executor.release.set()
        self.assertEqual('returned',self.wait(job)['phase'])
        self.assertEqual(1,len(self.executor.calls))
        self.assertEqual(1,self.f.db.execute('SELECT COUNT(*) FROM codex_executions').fetchone()[0])

    def test_abandoned_reservation_is_unknown_and_never_resumed(self):
        pending=Future()
        with patch.object(self.service.pool,'submit',return_value=pending):job=self.submit()
        self.assertEqual('starting',job['phase'])
        pending.cancel()
        self.service.close()
        with self.module.CodexOrchestrationService(self.f.f.db_path,self.executor) as other:
            self.assertEqual('unknown',other.get_status(self.f.f.user,self.f.session,job['execution_id'])['phase'])
            self.assertEqual(job['execution_id'],other.submit(self.f.f.user,self.f.session,self.preview['code'])['execution_id'])
        self.assertFalse(self.f.tree.exists())
        self.assertEqual([],self.executor.calls)

    def test_prelaunch_receipt_failure_keeps_original_exception(self):
        from runtime.router import codex_cli
        original=codex_cli._redirected
        with patch.object(codex_cli,'_redirected',side_effect=lambda p:Path(p).name=='codex-artifacts' or original(p)):
            job=self.submit()
            self.assertEqual('unknown',self.wait(job)['phase'])
        result=self.service.collect_result(self.f.f.user,self.f.session,job['execution_id'])
        self.assertEqual('OSError',result['exception']['type'])
        self.assertIn('receipt directory',result['exception']['traceback'])
        self.assertEqual([],self.executor.calls)


class LifecycleProjectionTests(unittest.TestCase):
    def test_atomic_job_creation_failure_never_observes_unbound_process(self):
        from runtime.router import codex_cli
        kernel=Mock()
        observed=[]
        with patch.object(codex_cli.subprocess,'Popen',side_effect=AssertionError('unbound fallback')), \
             patch.object(codex_cli,'_job_popen',side_effect=OSError('atomic Job creation failed')), \
             patch.object(codex_cli,'_windows_job',return_value=(kernel,123)), \
             patch.object(codex_cli,'_handoff_active',return_value=True):
            with self.assertRaises(OSError):
                codex_cli._run_monitored(['synthetic'],'','synthetic.db','u','p','h',
                                         process_observer=observed.append)
        self.assertEqual([],observed)
        kernel.CloseHandle.assert_called_once_with(123)

    def test_unrelated_error_text_is_not_timeout_proof(self):
        from runtime.router.orchestration import CodexOrchestrationService
        result=dict(status='unknown',reason='unrelated path named timeout',tests=[])
        self.assertEqual('unknown',CodexOrchestrationService._terminal(result,None))

    def test_late_stop_does_not_relabel_already_returned_work(self):
        from runtime.router.orchestration import CodexOrchestrationService
        result=dict(status='returned',reason=None,tests=[dict(exit_code=0)],
                    process_observation=dict(alive=False,stop_requested=True))
        self.assertEqual('returned',CodexOrchestrationService._terminal(result,None))

