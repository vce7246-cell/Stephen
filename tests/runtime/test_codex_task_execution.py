"""Single Task delegation in temporary worktrees; no real coding agent or model."""
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import unittest
from types import SimpleNamespace

from tests.runtime import test_codex_cli as fixtures
from runtime.conversation.control_approval import ControlApproval
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.router.service import AgentRouter
from runtime.router.task_execution import ClaudeCodeFakeExecutor, CodexTaskExecution
from runtime.scope.store import ScopeStore
from runtime.database.connection import connect
from unittest.mock import patch


class MockExecutor:
    executable = 'synthetic-codex'
    def __init__(self, mode='success'):
        self.mode, self.calls = mode, []

    def run(self, argv, prompt, *, stdout, stderr, **context):
        self.calls.append((argv, prompt, context))
        root = Path(argv[argv.index('--cd')+1])
        stdout.write('Mock Codex claims tests passed; this is NOT test evidence.\n')
        stderr.write('synthetic stderr\n')
        if self.mode == 'timeout': raise subprocess.TimeoutExpired(argv, 1)
        if self.mode == 'crash': raise SystemExit(23)
        if self.mode == 'unknown': return SimpleNamespace(returncode=None, reason='unknown')
        if self.mode == 'cancel': return SimpleNamespace(returncode=None, reason='cancelled')
        (root/'app.py').write_text('VALUE = '+('2' if self.mode == 'test_failure' else '1')+'\n')
        if self.mode == 'scope': (root/'outside.txt').write_text('outside approved files')
        if self.mode == 'new_file': (root/'extra.py').write_text('NEW = True\n')
        Path(argv[argv.index('--output-last-message')+1]).write_text('Mock implementation; claims tests passed.')
        return SimpleNamespace(returncode=7 if self.mode == 'failure' else 0, reason=None)


class TaskExecutionFixture:
    executor_type = MockExecutor
    handoff_executor = 'Codex'
    display_name = 'Codex'

    def setUp(self):
        self.f = fixtures.CodexCLITests()
        self.f.handoff_executor = self.handoff_executor
        self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.db, self.root = self.f.db, self.f.workspace
        (self.root/'app.py').write_text('VALUE = 0\n')
        (self.root/'test_app.py').write_text('import unittest\nfrom app import VALUE\nclass Check(unittest.TestCase):\n def test_value(self): self.assertEqual(1, VALUE)\n')
        subprocess.run(['git','-C',str(self.root),'add','app.py','test_app.py'],check=True,capture_output=True)
        subprocess.run(['git','-C',str(self.root),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','baseline'],check=True,capture_output=True)
        (self.root/'app.py').write_text('VALUE = 99\n')
        (self.root/'untracked.txt').write_text('Owner work; preserve exactly')
        self.session = 'executor-session'
        for sid, user in [(self.session,self.f.user),('other-session',self.f.user),('other-user','other')]:
            self.db.execute('INSERT INTO harness_sessions VALUES (?,?,?)',(sid,user,datetime.now(timezone.utc).isoformat()))
        self.executor = self.executor_type()
        module = importlib.import_module('runtime.router.task_execution')
        self.service = module.CodexTaskExecution(self.db, self.executor)
        self.tree = self.root.parent/'isolated-tree'
        self.original = self.original_state()

    def original_state(self):
        return ((self.root/'app.py').read_bytes(),(self.root/'untracked.txt').read_bytes(),
                subprocess.check_output(['git','-C',str(self.root),'status','--porcelain=v1','-uall']))

    def preview(self, **extra):
        args=dict(files=['app.py'], tests=['test_app'], timeout=30)
        args.update(extra)
        proposal = self.service.preview(self.f.user,self.session,self.f.task.task_id,
                                        self.root,self.tree,**args)
        self.approval_code = proposal['code']
        return proposal

    def confirm(self, **extra):
        return self.service.confirm(extra.get('user',self.f.user),extra.get('session',self.session), self.confirmation_code())

    def confirmation_code(self):
        return None


class TaskExecutionContract(TaskExecutionFixture):
    def test_preview_is_separate_and_does_not_launch_or_create_worktree(self):
        preview=self.preview()
        self.assertIn(self.display_name,preview['text']);self.assertIn('费用',preview['text'])
        self.assertIn('app.py',preview['text']);self.assertIn('test_app',preview['text'])
        self.assertFalse(self.tree.exists());self.assertEqual([],self.executor.calls)
        self.assertEqual(0,self.db.execute('SELECT COUNT(*) FROM codex_executions').fetchone()[0])

    def test_duplicate_preview_reuses_code_and_expiry(self):
        first=self.preview(); row=dict(self.db.execute('SELECT * FROM natural_control_approvals').fetchone())
        self.assertEqual(first,self.preview())
        self.assertEqual(row,dict(self.db.execute('SELECT * FROM natural_control_approvals').fetchone()))

    def test_unapproved_cannot_launch(self):
        with self.assertRaises(ValueError):self.confirm()
        self.assertEqual([],self.executor.calls)

    def test_cross_session_cannot_launch(self):
        self.preview()
        with self.assertRaises(ValueError):self.confirm(session='other-session')
        self.assertFalse(self.tree.exists());self.assertEqual([],self.executor.calls)

    def test_cross_user_cannot_launch(self):
        self.preview()
        with self.assertRaises(ValueError):self.confirm(user='other',session='other-user')
        self.assertFalse(self.tree.exists())

    def test_expiry_cannot_launch(self):
        self.preview();self.db.execute('UPDATE natural_control_approvals SET expires_at=?',((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),))
        with self.assertRaises(ValueError):self.confirm()
        self.assertEqual([],self.executor.calls)

    def test_cancel_cannot_launch(self):
        self.preview();ControlApproval(self.db).cancel(self.session,self.f.user)
        with self.assertRaises(ValueError):self.confirm()
        self.assertFalse(self.tree.exists())

    def test_goal_change_invalidates_confirmation(self):
        self.preview();GoalStore(self.db,self.f.project.project_id).set_field(self.f.user,self.f.task.goal_id[:8],'success_criteria','new criteria')
        with self.assertRaises(ValueError):self.confirm()
        self.assertFalse(self.tree.exists())

    def test_task_change_invalidates_confirmation(self):
        self.preview();self.db.execute("UPDATE personal_goal_tasks SET success_criteria='changed' WHERE task_id=?",(self.f.task.task_id,))
        with self.assertRaises(ValueError):self.confirm()
        self.assertEqual([],self.executor.calls)

    def test_original_changes_require_new_preview(self):
        self.preview();(self.root/'untracked.txt').write_text('changed after preview')
        with self.assertRaises(ValueError):self.confirm()
        self.assertFalse(self.tree.exists())

    def test_worktree_must_be_outside_original(self):
        self.tree=self.root/'nested'
        with self.assertRaises(ValueError):self.preview()

    def test_path_escape_is_rejected(self):
        with self.assertRaises(ValueError):self.preview(files=['../outside'])

    def test_shell_test_selector_is_rejected(self):
        with self.assertRaises(ValueError):self.preview(tests=['test_app; curl example.invalid'])

    def test_success_collects_evidence_without_completing_task(self):
        self.preview();result=self.confirm()
        self.assertEqual('returned',result['status']);self.assertEqual('needs_verification',result['review'])
        self.assertEqual(1,len(self.executor.calls));self.assertEqual(self.original,self.original_state())
        self.assertEqual('VALUE = 1\n',(self.tree/'app.py').read_text())
        self.assertEqual(0,result['tests'][0]['exit_code']);self.assertEqual('runtime',result['tests'][0]['source'])
        self.assertTrue(Path(result['diff_path']).is_file());self.assertTrue(Path(result['stdout_path']).is_file())
        evidence=self.db.execute('SELECT * FROM goal_progress_evidence WHERE evidence_id=?',(result['evidence_id'],)).fetchone()
        self.assertEqual(('pending_verification',0),(evidence['evidence_type'],evidence['valid']))
        self.assertEqual(self.f.task.task_id,json.loads(evidence['source_ref'])['task_id'])
        artifacts=self.db.execute('SELECT * FROM agent_artifacts').fetchall();self.assertEqual(1,len(artifacts));self.assertEqual('pending',artifacts[0]['status'])
        self.assertEqual('planned',GoalTaskStore(self.db,GoalStore(self.db,self.f.project.project_id)).get(self.f.user,self.f.task.task_id[:8]).status)
        self.assertEqual('confirmed',GoalStore(self.db,self.f.project.project_id).get(self.f.user,self.f.task.goal_id[:8]).status)

    def test_repeat_confirmation_does_not_launch_twice(self):
        self.preview();self.confirm()
        with self.assertRaises(ValueError):self.confirm()
        self.assertEqual(1,len(self.executor.calls))

    def test_pending_handoff_is_confirmed_only_with_execution_approval(self):
        self.db.execute("UPDATE agent_handoffs SET status='pending',approval_code='1234abcd'")
        self.preview();self.assertEqual('pending',self.db.execute('SELECT status FROM agent_handoffs').fetchone()[0])
        self.confirm();self.assertEqual(1,len(self.executor.calls))

    def test_can_prepare_handoff_from_task_without_existing_handoff(self):
        self.db.execute('DELETE FROM agent_handoffs');self.preview();self.confirm()
        self.assertEqual(1,len(self.executor.calls))

    def test_failure_preserves_partial_changes_and_exit_code(self):
        self.executor.mode='failure';self.preview();result=self.confirm()
        self.assertEqual('failed',result['status']);self.assertEqual(7,result['exit_code'])
        self.assertTrue((self.tree/'app.py').exists());self.assertEqual(self.original,self.original_state())
        self.assertTrue(result['evidence_id']);self.assertEqual([],result['tests'])

    def test_timeout_is_unknown_without_retry(self):
        self.executor.mode='timeout';self.preview();result=self.confirm()
        self.assertEqual('unknown',result['status']);self.assertEqual('timeout',result['reason']);self.assertEqual(1,len(self.executor.calls))
        with self.assertRaises(ValueError):self.confirm()

    def test_cancelled_process_is_unknown_not_success(self):
        self.executor.mode='cancel';self.preview();result=self.confirm()
        self.assertEqual('unknown',result['status']);self.assertEqual('cancelled',result['reason'])

    def test_unknown_is_not_replayed(self):
        self.executor.mode='unknown';self.preview();result=self.confirm()
        self.assertEqual('unknown',result['status']);self.assertEqual(1,len(self.executor.calls))

    def test_abrupt_exception_leaves_unknown_claim(self):
        self.executor.mode='crash';self.preview()
        with self.assertRaises(SystemExit):self.confirm()
        self.assertEqual('unknown',self.db.execute('SELECT status FROM codex_executions').fetchone()[0])
        with self.assertRaises(ValueError):self.confirm()
        self.assertEqual(1,len(self.executor.calls))

    def test_out_of_scope_changes_are_not_accepted(self):
        self.executor.mode='scope';self.preview();result=self.confirm()
        self.assertEqual('unknown',result['status']);self.assertIn('scope',result['reason'])
        self.assertEqual([],result['tests']);self.assertEqual(self.original,self.original_state())
        self.assertIn('outside.txt',Path(result['diff_path']).read_text())

    def test_codex_claim_is_not_test_success(self):
        self.executor.mode='test_failure';self.preview();result=self.confirm()
        self.assertEqual('returned',result['status']);self.assertNotEqual(0,result['tests'][0]['exit_code'])
        self.assertEqual('needs_verification',result['review'])

    def test_untracked_delivery_has_diff_and_hash(self):
        self.executor.mode='new_file';self.preview(files=['app.py','extra.py']);result=self.confirm()
        self.assertEqual({'app.py','extra.py'},{x['path'] for x in result['files']})
        self.assertIn('NEW = True',Path(result['diff_path']).read_text())

    def test_incomplete_dependency_blocks_preview(self):
        tasks=GoalTaskStore(self.db,GoalStore(self.db,self.f.project.project_id))
        prereq=tasks.create(self.f.user,self.f.task.goal_id[:8],'prerequisite','check')
        self.db.execute('INSERT INTO goal_task_dependencies(task_id,prerequisite_id) VALUES (?,?)',(self.f.task.task_id,prereq.task_id))
        with self.assertRaises(ValueError):self.preview()

    def test_concurrent_confirmation_launches_one_executor(self):
        self.preview();barrier=threading.Barrier(2)
        module=importlib.import_module('runtime.router.task_execution')
        def attempt():
            db=connect(self.f.db_path)
            try:
                service=module.CodexTaskExecution(db,self.executor);barrier.wait(timeout=10)
                try:return service.confirm(self.f.user,self.session,self.confirmation_code())['status']
                except ValueError:return 'rejected'
            finally:db.close()
        with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(lambda _:attempt(),range(2)))
        self.assertEqual(['rejected','returned'],sorted(results));self.assertEqual(1,len(self.executor.calls))

    def test_artifacts_and_return_still_require_user_evidence(self):
        self.preview();result=self.confirm()
        handoff=self.db.execute('SELECT * FROM agent_handoffs').fetchone()
        self.assertFalse(AgentRouter(self.db).review_return(self.f.user,self.f.project.project_id,handoff['handoff_id'][:8],True,'accept without evidence'))
        task=GoalTaskStore(self.db,GoalStore(self.db,self.f.project.project_id))
        self.assertIsNone(task.complete(self.f.user,self.f.task.task_id[:8])[0])
        self.assertEqual('pending_verification',self.db.execute('SELECT evidence_type FROM goal_progress_evidence WHERE evidence_id=?',(result['evidence_id'],)).fetchone()[0])

    def test_result_manifest_is_hash_bound_to_pending_evidence(self):
        self.preview();result=self.confirm()
        row=self.db.execute('SELECT source_ref FROM goal_progress_evidence WHERE evidence_id=?',(result['evidence_id'],)).fetchone()
        source=json.loads(row[0]);import hashlib
        self.assertEqual(source['result_sha256'],hashlib.sha256(Path(source['result_path']).read_bytes()).hexdigest())
        self.assertEqual('UNKNOWN',result['billing']['cost'])

    def test_process_adapter_collects_real_synthetic_stdout_stderr(self):
        module=importlib.import_module('runtime.router.task_execution')
        out=self.root.parent/'standin.stdout';err=self.root.parent/'standin.stderr'
        argv=[sys.executable,'-B','-c','import sys; sys.stdin.read(); print("synthetic output"); print("synthetic error",file=sys.stderr)']
        with out.open('w',encoding='utf-8') as stdout,err.open('w',encoding='utf-8') as stderr:
            result=module.codex_cli._run_monitored(argv,'synthetic prompt',stdout=stdout,stderr=stderr,
                db_file=str(self.f.db_path),user_ref=self.f.user,project_id=self.f.project.project_id,
                handoff_id=AgentRouter(self.db).detail(self.f.user,self.f.project.project_id,self.f.handoff)['handoff_id'],
                timeout=10,active=lambda:True,executor=getattr(self.executor,'executor_name','codex'))
        self.assertEqual(0,result);self.assertIn('synthetic output',out.read_text());self.assertIn('synthetic error',err.read_text())

    def test_process_adapter_timeout_stops_synthetic_process(self):
        module=importlib.import_module('runtime.router.task_execution')
        out=self.root.parent/'timeout.stdout';err=self.root.parent/'timeout.stderr'
        outcome={}
        with out.open('w') as stdout,err.open('w') as stderr:
            result=module.codex_cli._run_monitored([sys.executable,'-B','-c','import time; time.sleep(20)'],'synthetic',
                stdout=stdout,stderr=stderr,db_file=str(self.f.db_path),user_ref=self.f.user,
                project_id=self.f.project.project_id,handoff_id=AgentRouter(self.db).detail(self.f.user,self.f.project.project_id,self.f.handoff)['handoff_id'],
                timeout=1,active=lambda:True,outcome=outcome,executor=getattr(self.executor,'executor_name','codex'))
        self.assertIsNone(result);self.assertEqual('timeout',outcome['reason'])

    def test_process_adapter_rechecks_revocation_before_popen(self):
        module=importlib.import_module('runtime.router.task_execution')
        outcome={}
        with patch('runtime.router.codex_cli.subprocess.Popen') as spawn:
            result=module.codex_cli._run_monitored(['synthetic-codex'],'synthetic',stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,db_file=str(self.f.db_path),user_ref=self.f.user,
                project_id=self.f.project.project_id,handoff_id=AgentRouter(self.db).detail(self.f.user,self.f.project.project_id,self.f.handoff)['handoff_id'],
                timeout=10,active=lambda:False,outcome=outcome,executor=getattr(self.executor,'executor_name','codex'))
        spawn.assert_not_called();self.assertIsNone(result);self.assertEqual('cancelled_or_revoked',outcome['reason'])

    def test_sensitive_project_cannot_preview_execution(self):
        self.db.execute("UPDATE projects SET sensitivity='sensitive' WHERE project_id=?",(self.f.project.project_id,))
        with self.assertRaises(ValueError):self.preview()

    def test_expired_goal_cannot_preview_execution(self):
        self.db.execute('UPDATE personal_goals SET deadline_note=? WHERE goal_id=?',((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),self.f.task.goal_id))
        with self.assertRaises(ValueError):self.preview()

    def test_filters_are_rejected_before_reading_working_diff(self):
        (self.root/'.gitattributes').write_text('*.py filter=lfs\n')
        subprocess.run(['git','-C',str(self.root),'add','.gitattributes'],check=True,capture_output=True)
        module=importlib.import_module('runtime.router.task_execution')
        with patch.object(module,'_source_hash',side_effect=AssertionError('must not run filtered diff')) as digest:
            with self.assertRaisesRegex(ValueError,'filter'):self.preview()
        digest.assert_not_called();self.assertEqual([],self.executor.calls)

    def test_committed_filter_is_rejected_even_when_staged_attributes_removed(self):
        (self.root/'.gitattributes').write_text('*.py filter=lfs\n')
        subprocess.run(['git','-C',str(self.root),'add','.gitattributes'],check=True,capture_output=True)
        subprocess.run(['git','-C',str(self.root),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','attributes'],check=True,capture_output=True)
        subprocess.run(['git','-C',str(self.root),'rm','--cached','.gitattributes'],check=True,capture_output=True)
        with self.assertRaisesRegex(ValueError,'filter'):self.preview()

class CodexTaskExecutionTests(TaskExecutionContract, unittest.TestCase):
    def test_executable_options_forbid_permission_escalation(self):
        self.preview();self.confirm();argv=self.executor.calls[0][0]
        self.assertIn('approval_policy="never"',argv)
        self.assertIn('sandbox_workspace_write.network_access=false',argv)
        self.assertIn('sandbox_workspace_write.writable_roots=[]',argv)
        self.assertIn('workspace-write',argv)

    def test_cli_preview_and_confirmation_use_same_service_and_session(self):
        module=importlib.import_module('runtime.router.task_execution')
        sid='S-1-5-21-1000';binding=self.root.parent/'binding.json'
        binding.write_text(json.dumps({'windows_sid':sid,'user_ref':self.f.user}))
        self.db.execute('INSERT INTO conversation_sessions VALUES (?,?,?,?,?,?)',('cli','local-control',sid,self.f.user,self.session,datetime.now(timezone.utc).isoformat()))
        proposal=self.root.parent/'proposal.json'
        proposal.write_text(json.dumps(dict(task_id=self.f.task.task_id,repository=str(self.root),worktree=str(self.tree),files=['app.py'],tests=['test_app'],timeout=30)))
        args=['--db',str(self.f.db_path),'--binding',str(binding),'--session',self.session]
        out=StringIO()
        with patch('runtime.cli.__main__.windows_sid',return_value=sid),redirect_stdout(out):
            self.assertEqual(0,module.main([*args,'--proposal',str(proposal),'preview'],executor=self.executor))
            code=self.db.execute('SELECT approval_code FROM natural_control_approvals').fetchone()[0]
            self.assertEqual(0,module.main([*args,'confirm'],executor=self.executor))
        self.assertEqual(1,len(self.executor.calls));self.assertNotIn(code,out.getvalue())


class ClaudeContractExecutor(MockExecutor):
    executable = ClaudeCodeFakeExecutor.executable
    executor_name = ClaudeCodeFakeExecutor.executor_name


class ClaudeTaskFixture(TaskExecutionFixture):
    handoff_executor = 'ClaudeCode'
    display_name = 'Claude Code'
    executor_type = ClaudeCodeFakeExecutor

    def confirmation_code(self):
        return getattr(self, 'approval_code', None)


class ClaudeTaskContractTests(ClaudeTaskFixture, TaskExecutionContract, unittest.TestCase):
    executor_type = ClaudeContractExecutor

    def test_confirmation_requires_explicit_code(self):
        self.preview()
        with self.assertRaises(ValueError):
            self.service.confirm(self.f.user, self.session)
        self.assertEqual([], self.executor.calls)
        self.assertFalse(self.tree.exists())

    def test_codex_cannot_claim_claude_confirmation(self):
        proposal = self.preview()
        codex = MockExecutor()
        with self.assertRaises(ValueError):
            CodexTaskExecution(self.db, codex).confirm(self.f.user, self.session, proposal['code'])
        self.assertEqual([], codex.calls)
        self.assertEqual([], self.executor.calls)
        self.assertFalse(self.tree.exists())


class ClaudeCodeFakeTaskExecutionTests(ClaudeTaskFixture, unittest.TestCase):
    def test_preview_and_confirm_launch_claude_fake_once(self):
        self.preview()
        self.assertEqual('claude_code', self.db.execute('SELECT executor FROM agent_handoffs').fetchone()[0])
        self.assertFalse(self.tree.exists())
        self.assertEqual(0, len(self.executor.calls))
        result = self.confirm()
        self.assertEqual('returned', result['status'])
        self.assertEqual(1, len(self.executor.calls))
        with self.assertRaises(ValueError): self.confirm()
        self.assertEqual(1, len(self.executor.calls))

    def test_unknown_claude_fake_is_not_replayed(self):
        self.executor.mode = 'unknown'
        self.preview()
        result = self.confirm()
        self.assertEqual('unknown', result['status'])
        self.assertEqual(1, len(self.executor.calls))
        with self.assertRaises(ValueError): self.confirm()
