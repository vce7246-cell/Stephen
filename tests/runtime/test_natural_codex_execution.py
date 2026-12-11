"""Shared natural execution entry, synthetic callbacks, SQLite and Git only."""
import base64
import json
import subprocess
import sys
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from uuid import uuid4
from unittest.mock import patch
import sqlite3
from contextlib import closing

from tests.runtime import test_codex_task_execution as b1
from tests.runtime import test_wecom_adapter as protocol
from runtime.cli.__main__ import execute
from runtime.conversation.business import business_gateway
from runtime.conversation.wecom import WeComAdapter,WeComConfig
from runtime.conversation.wecom_callback import WeComCallbackApp,WeComCallbackService,WeComDeliveryStore
from runtime.conversation.control_approval import ControlApproval
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.router import task_execution
from runtime.scope.store import ScopeStore


class MockExecutor(b1.MockExecutor):
    is_mock=True


class Outbound:
    def __init__(self):self.calls=[]
    def send_text(self,sender,text):self.calls.append((sender,text))


class NaturalCodexTests(unittest.TestCase):
    def setUp(self):
        self.f=b1.CodexTaskExecutionTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.db,self.root,self.task=self.f.db,self.f.root,self.f.f.task
        self.user,self.project=self.f.f.user,self.f.f.project
        self.executor=MockExecutor();self.plans={self.task.task_id:dict(repository=str(self.root),worktree=str(self.f.tree),files=['app.py'],tests=['test_app'],timeout=30)}
        self.plan=lambda user,project,task:self.plans.get(task)
        self.protocol=protocol.WeComTests();self.protocol.config=WeComConfig('synthetic-corp',7,'synthetic-token',base64.b64encode(b'0'*32).decode().rstrip('='),'synthetic-secret',{'alice':self.user,'bob':self.user})
        self.outbound=Outbound();self.messages={};self.rebuild()

    def rebuild(self,*,enabled=True):
        adapter=WeComAdapter(self.protocol.config,self.outbound)
        options=dict(codex_executor=self.executor,codex_plans=self.plan) if enabled else {}
        self.gateway=business_gateway(self.db,(adapter,),humanize=True,**options)
        self.service=WeComCallbackService(adapter,WeComDeliveryStore(self.f.f.db_path),lambda:self.gateway)
        self.app=WeComCallbackApp(self.service)

    def cli(self,text,*,mid=None,sender='owner-cli',user=None):
        return execute(self.db,user or self.user,sender,text,mid,None,presentation=True,
                       codex_executor=self.executor,codex_plans=self.plan)[0]

    def phone(self,text,*,mid=None,sender='alice'):
        mid=mid or uuid4().hex;key=(mid,text,sender)
        if key not in self.messages:self.messages[key]=self.protocol.callback(text=text,msg_id=mid,sender=sender)
        query,body=self.messages[key]
        self.assertEqual('200 OK',self.protocol.call_app(self.app,'POST',query,body)[0]);self.service.process_one()
        return self.outbound.calls[-1][1] if self.outbound.calls else ''

    def session(self,channel='cli',sender=None):
        return self.db.execute('SELECT harness_session_ref FROM conversation_sessions WHERE channel=? AND sender_ref=?',(channel,sender or ('owner-cli' if channel=='cli' else 'alice'))).fetchone()[0]

    def approval(self,channel='cli',sender=None):
        row=self.db.execute('SELECT * FROM natural_control_approvals WHERE session_id=?',(self.session(channel,sender),)).fetchone()
        return dict(row) if row else None

    def assert_intact(self):
        self.assertEqual('planned',GoalTaskStore(self.db,GoalStore(self.db,self.project.project_id)).get(self.user,self.task.task_id[:8]).status)
        self.assertEqual('confirmed',GoalStore(self.db,self.project.project_id).get(self.user,self.task.goal_id[:8]).status)
        self.assertEqual(self.f.original,self.f.original_state())

    def test_cli_natural_preview_confirm_and_query(self):
        preview=self.cli('执行这个任务');self.assertIn('执行预览',preview.text);self.assertEqual([],self.executor.calls)
        result=self.cli('确认');self.assertIn('模拟执行',result.text);self.assertEqual(1,len(self.executor.calls))
        self.assertIn('待',self.cli('查看执行结果').text);self.assert_intact()

    def test_wecom_natural_preview_confirm_and_query(self):
        preview=self.phone('让 Codex 开始处理这个 Task');self.assertIn('执行预览',preview)
        self.assertIn('模拟执行',self.phone('确认'));self.assertEqual(1,len(self.executor.calls))
        self.assertIn('待',self.phone('查看执行结果'));self.assert_intact()

    def test_two_entries_share_preview_and_binding_logic(self):
        cli=self.cli('执行这个任务').text;phone=self.phone('让 Codex 开始处理这个 Task')
        self.assertEqual(cli,phone)
        self.assertEqual(self.approval()['command'],self.approval('wecom')['command'])

    def test_preview_shows_dirty_untracked_baseline_and_included_files(self):
        text=self.cli('执行这个任务').text
        for value in ['app.py','untracked.txt','Commit','Worktree','test_app','30','费用','发布']:self.assertIn(value,text)
        for value in [self.task.task_id,self.project.project_id,self.approval()['approval_code']]:self.assertNotIn(value,text)
        self.assertIn('不会',text)

    def test_cancel_execution_only(self):
        self.phone('执行这个任务');self.assertIn('取消',self.phone('取消'))
        self.assertEqual('expired',self.approval('wecom')['status']);self.assertEqual([],self.executor.calls)
        self.phone('确认');self.assertEqual([],self.executor.calls)

    def test_duplicate_preview_preserves_approval_and_expiry(self):
        self.phone('执行这个任务');before=self.approval('wecom')
        self.assertIn('已有',self.phone('让 Codex 开始处理这个 Task'))
        self.assertEqual(before,self.approval('wecom'))

    def test_same_wecom_message_id_is_deduplicated(self):
        self.phone('执行这个任务',mid='same-preview');before=self.approval('wecom')
        self.phone('执行这个任务',mid='same-preview');self.assertEqual(before,self.approval('wecom'))
        self.assertEqual(1,len(self.outbound.calls))

    def test_repeated_confirmation_never_restarts(self):
        self.phone('执行这个任务');self.phone('确认',mid='same-confirm');self.phone('确认',mid='same-confirm');self.phone('确认')
        self.assertEqual(1,len(self.executor.calls));self.assert_intact()

    def test_plain_confirmation_without_preview_never_runs(self):
        self.cli('确认');self.phone('确认');self.assertEqual([],self.executor.calls)

    def test_discussion_does_not_generate_execution_preview(self):
        for message in ['我想讨论如何让 Codex 开始处理项目任务','如何执行这个任务？','我说确认只是表示听懂了']:
            self.cli(message)
        self.assertIsNone(self.approval());self.assertEqual([],self.executor.calls)

    def test_multiple_tasks_ask_and_named_selection_previews(self):
        tasks=GoalTaskStore(self.db,GoalStore(self.db,self.project.project_id));tasks.create(self.user,self.task.goal_id[:8],'另一个任务','核对另一个测试')
        self.assertIn('哪个任务',self.cli('执行这个任务').text);self.assertIsNone(self.approval())
        self.assertIn('执行预览',self.cli(self.task.title).text);self.assertEqual([],self.executor.calls)

    def test_task_detail_supplies_same_session_reference(self):
        GoalTaskStore(self.db,GoalStore(self.db,self.project.project_id)).create(self.user,self.task.goal_id[:8],'另一个任务','测试')
        self.cli('目标任务详情 '+self.task.task_id[:8]);self.assertIn('执行预览',self.cli('执行这个任务').text)

    def test_reference_does_not_cross_sessions(self):
        GoalTaskStore(self.db,GoalStore(self.db,self.project.project_id)).create(self.user,self.task.goal_id[:8],'另一个任务','测试')
        self.cli('目标任务详情 '+self.task.task_id[:8]);self.assertIn('哪个任务',self.cli('执行这个任务',sender='another-cli').text)

    def test_cross_session_confirmation_is_rejected(self):
        self.phone('执行这个任务');self.phone('确认',sender='bob')
        self.assertEqual([],self.executor.calls);self.assertEqual('pending',self.approval('wecom')['status'])

    def test_cross_user_confirmation_is_rejected(self):
        self.cli('执行这个任务');self.cli('确认',sender='other-cli',user='other')
        self.assertEqual([],self.executor.calls);self.assertEqual('pending',self.approval()['status'])

    def test_expired_execution_approval_is_not_consumed(self):
        self.cli('执行这个任务');self.db.execute('UPDATE natural_control_approvals SET expires_at=?',((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),))
        self.assertIn('过期',self.cli('确认').text);self.assertEqual([],self.executor.calls)
        self.assertNotEqual('consumed',self.approval()['status'])

    def test_plan_change_rejects_old_approval(self):
        self.cli('执行这个任务');self.plans[self.task.task_id]['tests']=['test_other']
        self.assertIn('变化',self.cli('确认').text);self.assertEqual([],self.executor.calls)
        self.assertNotEqual('consumed',self.approval()['status'])

    def test_goal_revision_change_rejects_old_approval(self):
        self.cli('执行这个任务');GoalStore(self.db,self.project.project_id).set_field(self.user,self.task.goal_id[:8],'success_criteria','changed')
        self.cli('确认');self.assertEqual([],self.executor.calls)

    def test_mode_change_rejects_old_approval(self):
        self.cli('执行这个任务');ScopeStore(self.db).select(self.user,None)
        self.cli('确认');self.assertEqual([],self.executor.calls)

    def test_other_pending_operation_is_neither_replaced_nor_consumed(self):
        self.cli('当前模式');session=self.session()
        command=f'创建目标任务 {self.task.goal_id[:8]}：待确认创建；完成标准：检查'
        ControlApproval(self.db).preview(session,self.user,command,self.project.project_id)
        before=self.approval();self.assertIn('待确认',self.cli('执行这个任务').text)
        self.cli('确认');self.cli('取消')
        self.assertEqual(before,self.approval());self.assertEqual([],self.executor.calls)

    def test_missing_plan_does_not_infer_permissions(self):
        self.plans.clear();self.assertIn('计划',self.cli('执行这个任务').text)
        self.assertIsNone(self.approval());self.assertEqual([],self.executor.calls)

    def test_original_untracked_target_cannot_be_assumed_available(self):
        self.plans[self.task.task_id]['files']=['untracked.txt']
        self.assertIn('基线',self.cli('执行这个任务').text);self.assertIsNone(self.approval())

    def test_personal_mode_does_not_dispatch_project_task(self):
        ScopeStore(self.db).select(self.user,None);self.assertIn('项目',self.cli('执行这个任务').text)
        self.assertIsNone(self.approval());self.assertEqual([],self.executor.calls)

    def test_default_gateway_never_constructs_real_executor(self):
        self.rebuild(enabled=False);self.phone('执行这个任务');self.phone('确认')
        self.assertEqual([],self.executor.calls);self.assertFalse(self.f.tree.exists())

    def test_real_process_executor_is_rejected_by_shared_mock_entry(self):
        from runtime.router.task_execution import CodexProcessExecutor
        with self.assertRaises(ValueError):business_gateway(self.db,(),codex_executor=CodexProcessExecutor(),codex_plans=self.plan)

    def test_unknown_preview_delivery_cannot_authorize_execution(self):
        self.phone('执行这个任务');mid=self.db.execute("SELECT message_id FROM wecom_deliveries ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        self.db.execute("UPDATE wecom_deliveries SET status='unknown' WHERE message_id=?",(mid,))
        self.assertIn('送达',self.phone('确认'));self.assertEqual([],self.executor.calls)
        self.assertEqual('unknown',self.db.execute('SELECT status FROM wecom_deliveries WHERE message_id=?',(mid,)).fetchone()[0])

    def test_mock_result_links_task_execution_artifact_evidence(self):
        verifier_calls = []

        def run_fixture_command(argv, **kwargs):
            if argv[0] == 'git':
                return subprocess.run(argv, **kwargs)
            # Replace only the fixture unittest result; the original Runner still guards process creation.
            self.assertEqual([sys.executable, '-B', '-m', 'unittest', 'test_app'], argv)
            self.assertEqual(dict(cwd=self.f.tree.resolve(), capture_output=True, timeout=30, check=False), kwargs)
            self.assertEqual('VALUE = 1', (self.f.tree / 'app.py').read_text().strip())
            verifier_calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, b'Synthetic verifier result; no subprocess run.\n', b'')

        process_fixture = SimpleNamespace(run=run_fixture_command, TimeoutExpired=subprocess.TimeoutExpired,
                                          SubprocessError=subprocess.SubprocessError)
        self.phone('执行这个任务')
        with patch.object(task_execution, 'subprocess', process_fixture):
            self.phone('确认')
        self.assertEqual(1, len(verifier_calls))
        execution = self.db.execute('SELECT * FROM codex_executions').fetchone()
        self.assertIsNotNone(execution)
        self.assertEqual('returned', execution['status'])
        evidence = self.db.execute('SELECT * FROM goal_progress_evidence').fetchone()
        self.assertIsNotNone(evidence)
        artifact = self.db.execute('SELECT * FROM agent_artifacts').fetchone()
        self.assertIsNotNone(artifact, json.loads(evidence['source_ref'])['result'])
        self.assertEqual(execution['execution_id'], artifact['execution_id'])
        self.assertEqual(self.task.task_id, artifact['task_id'])
        self.assertEqual(0, evidence['valid'])
        self.assertIn(execution['execution_id'], evidence['source_ref'])
        self.assert_intact()

    def test_same_message_id_with_changed_content_is_rejected(self):
        self.phone('执行这个任务',mid='body-bound');before=self.approval('wecom')
        query,body=self.protocol.callback(text='确认',msg_id='body-bound',sender='alice')
        self.assertEqual('401 Unauthorized',self.protocol.call_app(self.app,'POST',query,body)[0])
        self.assertEqual(before,self.approval('wecom'));self.assertEqual([],self.executor.calls)

    def test_task_creation_does_not_replace_pending_execution(self):
        self.cli('执行这个任务');before=self.approval()
        self.assertIn('待确认',self.cli('帮我创建一个任务：另一个任务').text)
        self.cli('确认');self.assertEqual(before,self.approval());self.assertEqual([],self.executor.calls)

    def test_new_task_preview_after_result_owns_its_confirmation(self):
        self.cli('执行这个任务');self.cli('确认')
        self.cli('帮我创建一个任务：新文档任务；范围：只整理文档；验收：内容准确')
        row=self.approval();self.assertTrue(row['command'].startswith('创建目标任务 '))
        self.cli('确认');self.assertEqual('consumed',self.approval()['status'])
        self.assertEqual(2,self.db.execute('SELECT COUNT(*) FROM personal_goal_tasks').fetchone()[0]);self.assertEqual(1,len(self.executor.calls))

    def test_project_name_does_not_silently_select_current_project_task(self):
        ScopeStore(self.db).create(self.user,'另一个开发项目')
        self.assertIn('其他项目',self.cli('让 Codex 开始处理另一个开发项目的任务').text)
        self.assertIsNone(self.approval());self.assertEqual([],self.executor.calls)

    def test_task_state_change_blocks_confirmation(self):
        self.cli('执行这个任务');GoalTaskStore(self.db,GoalStore(self.db,self.project.project_id)).start(self.user,self.task.task_id[:8])
        self.cli('确认');self.assertEqual([],self.executor.calls);self.assertNotEqual('consumed',self.approval()['status'])

    def test_expired_query_is_not_shown_as_valid_pending(self):
        self.cli('执行这个任务');self.db.execute('UPDATE natural_control_approvals SET expires_at=?',((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),))
        self.assertIn('过期',self.cli('查看当前执行审批').text);self.assertEqual([],self.executor.calls)

    def test_unknown_result_is_not_presented_as_success(self):
        self.executor.mode='unknown';self.cli('执行这个任务')
        self.assertIn('未成功完成',self.cli('确认').text);self.assertEqual(1,len(self.executor.calls))
        self.cli('确认');self.assertEqual(1,len(self.executor.calls))

    def test_changed_result_file_is_reported_without_reexecution(self):
        self.cli('执行这个任务');self.cli('确认')
        row=self.db.execute('SELECT handoff_id FROM codex_executions').fetchone()
        path=self.f.f.db_path.parent/'codex-deliveries'/row[0]/'result.json';path.write_text('{}')
        self.assertIn('变化',self.cli('查看执行结果').text);self.assertEqual(1,len(self.executor.calls))

    def test_stale_detail_context_is_not_silently_reused(self):
        self.cli('目标任务详情 '+self.task.task_id[:8]);GoalTaskStore(self.db,GoalStore(self.db,self.project.project_id)).start(self.user,self.task.task_id[:8])
        self.assertIn('变化',self.cli('执行这个任务').text);self.assertIsNone(self.approval())

    def test_confirmation_calls_original_claim_exactly_once(self):
        self.phone('执行这个任务');original=ControlApproval.claim
        with patch.object(ControlApproval,'claim',autospec=True,side_effect=original) as claim:
            self.phone('确认')
        self.assertEqual(1,claim.call_count);self.assertEqual(1,len(self.executor.calls))

    def test_cli_claim_and_execution_reservation_are_committed_before_mock(self):
        class InspectingMock(MockExecutor):
            def run(actor,argv,prompt,**context):
                with closing(sqlite3.connect(context['db_file'])) as observer:
                    self.assertEqual('running',observer.execute('SELECT status FROM codex_executions').fetchone()[0])
                    self.assertEqual('consumed',observer.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
                return super().run(argv,prompt,**context)
        self.executor=InspectingMock();self.cli('执行这个任务');self.cli('确认')
        self.assertEqual(1,len(self.executor.calls))

    def test_other_entry_old_preview_cannot_reexecute_same_task(self):
        self.cli('执行这个任务');self.phone('执行这个任务');self.cli('确认')
        self.phone('确认');self.assertEqual(1,len(self.executor.calls))
        self.assertNotEqual('consumed',self.approval('wecom')['status'])

    def test_numbered_selection_and_choice_state_change(self):
        GoalTaskStore(self.db,GoalStore(self.db,self.project.project_id)).create(self.user,self.task.goal_id[:8],'另一个任务','测试')
        self.cli('执行这个任务');self.assertIn('执行预览',self.cli('第一个').text)

    def test_preview_too_large_cannot_be_confirmed_after_transport_truncation(self):
        self.db.execute('UPDATE projects SET name=? WHERE project_id=?',('超长项目名称'*10,self.project.project_id))
        # The protocol limit is checked against the complete preview, including all baseline files.
        for i in range(60):(self.root/('long_untracked_name_'+str(i)+'.txt')).write_text('owner data')
        self.assertIn('过长',self.phone('执行这个任务'));self.phone('确认')
        self.assertEqual([],self.executor.calls)

    def test_pending_execution_query_detects_changed_plan(self):
        self.cli('执行这个任务');self.plans[self.task.task_id]['timeout']=31
        self.assertIn('变化',self.cli('查看当前执行审批').text)

    def test_preview_metadata_cannot_confirm_a_different_task_binding(self):
        self.cli('执行这个任务')
        row=self.db.execute("SELECT rowid,response_json FROM conversation_messages WHERE channel='cli' ORDER BY rowid DESC LIMIT 1").fetchone()
        payload=json.loads(row['response_json']);payload['execution_context']['task_id']='f'*32
        self.db.execute('UPDATE conversation_messages SET response_json=? WHERE rowid=?',(json.dumps(payload),row['rowid']))
        self.assertIn('变化',self.cli('确认').text);self.assertEqual([],self.executor.calls)
        self.assertEqual('pending',self.approval()['status'])

    def test_recently_created_task_is_reference_but_not_execution_authority(self):
        self.cli('帮我创建一个任务：第二项修复；范围：仅修改 app.py；验收：离线测试通过');self.cli('确认')
        new_task=self.db.execute('SELECT task_id FROM personal_goal_tasks WHERE title=?',('第二项修复',)).fetchone()[0]
        self.assertEqual([],self.executor.calls)
        self.plans[new_task]=dict(self.plans[self.task.task_id])
        self.assertIn('第二项修复',self.cli('执行这个任务').text)
        self.assertEqual([],self.executor.calls);self.assertEqual('pending',self.approval()['status'])

    def test_created_task_reference_does_not_cross_protocol_session(self):
        self.cli('帮我创建一个任务：第二项修复；范围：仅修改 app.py；验收：离线测试通过');self.cli('确认')
        self.assertIn('哪个任务',self.phone('执行这个任务'));self.assertEqual([],self.executor.calls)

    def test_mock_preview_cannot_be_claimed_by_real_executor_interface(self):
        from runtime.router.task_execution import CodexTaskExecution,CodexProcessExecutor
        self.cli('执行这个任务');before=self.approval()
        service=CodexTaskExecution(self.db,CodexProcessExecutor())
        with patch('runtime.router.codex_cli.execute',side_effect=AssertionError('real dispatch forbidden')) as dispatch:
            with self.assertRaises(ValueError):service.confirm(self.user,self.session())
        dispatch.assert_not_called();self.assertEqual(before,self.approval());self.assertFalse(self.f.tree.exists())
