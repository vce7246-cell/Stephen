"""Phase 2: one main planner and two channels, with no real agents or network."""
import json
import threading
import time
import unittest
from uuid import uuid4
from datetime import datetime,timezone
from datetime import timedelta
from unittest.mock import patch

from runtime.harness import Harness, HarnessContext, LLMPlanner
from runtime.harness.gateway import HarnessGateway
from runtime.harness.store import HarnessStore
from runtime.conversation.adapter import LocalMockAdapter
from tests.runtime import test_natural_codex_execution as natural
from tests.runtime import test_codex_orchestration as background
from tests.runtime import test_harness_mvp as tools


class Model:
    is_mock = True
    model_id = 'phase2-mock'
    provider_id = 'mock'

    def __init__(self, choice='CODEX', reason='需要修改并验证项目文件'):
        self.choice, self.reason, self.calls = choice, reason, []

    def complete_plan(self, request):
        self.calls.append(request)
        return json.dumps(dict(user_intent=self.reason, goal='请补充目标和验收标准',
                               candidate_capability=self.choice), ensure_ascii=False)

    def complete_response(self, request):
        return json.dumps(dict(response='可以先做一个小范围、可验证的方案。'))


class DecisionTests(unittest.TestCase):
    def test_five_structured_paths_and_reason(self):
        for choice, kind in [('DIRECT','direct'),('CODEX','codex'),('CLARIFY','needs_input'),
                             ('BLOCKED','blocked')]:
            with self.subTest(choice=choice):
                planner = LLMPlanner(Model(choice), agent_decisions=True)
                candidate = planner.propose(HarnessContext('这件事请你来判断',(),(),(), agent_decisions=True))
                self.assertEqual(kind,candidate.kind)
                self.assertTrue(candidate.reason)

    def test_old_planner_cannot_select_codex(self):
        from runtime.harness.planner import PlanValidationError
        with self.assertRaises(PlanValidationError):
            LLMPlanner(Model()).propose(HarnessContext('x',(),(),()))

    def test_tool_choice_runs_existing_capability_from_both_channels(self):
        fixture=tools.HarnessTests();fixture.setUp();self.addCleanup(fixture.tearDown)
        model=Model('ai_research.search','使用已有授权的公开资料工具')
        def plan(request):
            model.calls.append(request)
            return json.dumps(dict(user_intent='使用已有授权的公开资料工具',goal='整理资料',
                candidate_capability='finish' if request['previous_tool_summaries'] else 'ai_research.search'))
        model.complete_plan=plan
        from runtime.conversation.orchestration import ChannelOrchestrationRuntime
        from runtime.conversation.wecom import WeComAdapter
        from dataclasses import replace
        protocol=natural.NaturalCodexTests();protocol.setUp();self.addCleanup(protocol.doCleanups)
        adapter=WeComAdapter(replace(protocol.protocol.config,sender_users={'alice':'user'}),protocol.outbound)
        path=fixture.db.execute('PRAGMA database_list').fetchone()['file']
        executor=background.ControlledExecutor()
        runtime=ChannelOrchestrationRuntime(path,executor,lambda db:HarnessGateway(fixture.harness(
            LLMPlanner(model,agent_decisions=True),agent_decisions=True,store=HarnessStore(db))),lambda *args:None)
        self.addCleanup(runtime.close)
        gateway=runtime.gateway(fixture.db,(LocalMockAdapter({'owner':'user'},channel='cli'),adapter),user_ref='user')
        payload=dict(sender_ref='owner',conversation_ref='owner',text='今天AI领域有什么更新',message_id=uuid4().hex,
                     received_at=datetime.now(timezone.utc).isoformat())
        cli=gateway.receive('cli',payload)
        query,body=protocol.protocol.callback(text='今天AI领域有什么更新',msg_id=uuid4().hex,sender='alice')
        phone=gateway.receive('wecom',adapter.decode_callback(query,body))
        for response in (cli,phone):
            self.assertEqual('completed',response.status)
            self.assertIn('已有授权工具',response.text)
            self.assertEqual('tool',response.execution_context['decision'])
        self.assertTrue(fixture.public.calls)
        self.assertEqual([],executor.calls)

    def test_existing_authorized_tool_is_executed_by_harness(self):
        fixture=tools.HarnessTests();fixture.setUp();self.addCleanup(fixture.tearDown)
        model=Model('ai_research.search','需要当前公开资料，使用已有授权研究工具')
        original=model.complete_plan
        def propose(request):
            if request['previous_tool_summaries']:model.choice='finish'
            return original(request)
        model.complete_plan=propose
        harness=fixture.harness(LLMPlanner(model,agent_decisions=True),agent_decisions=True)
        session=harness.create_session('user')
        result=HarnessGateway.__new__(HarnessGateway)
        task=harness.append_turn(session,'user','今天AI领域有什么更新')
        reply=harness.continue_task(session,'user',task)
        self.assertEqual('completed',reply.state)
        self.assertEqual(2,len(fixture.public.calls))


class UnifiedChannelTests(unittest.TestCase):
    def setUp(self):
        self.f=natural.NaturalCodexTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.db,self.user,self.project,self.task=self.f.db,self.f.user,self.f.project,self.f.task
        self.executor=background.ControlledExecutor(hold=True)
        self.model=Model()
        from runtime.scope.store import ScopeStore
        from runtime.scope.responder import project_model_identity
        scope=ScopeStore(self.db);identity=project_model_identity(self.model)
        code=scope.preview_model_access(self.user,self.project.project_id,identity)
        self.assertTrue(scope.confirm_model_access(self.user,self.project.project_id,identity,code))
        from runtime.conversation.orchestration import ChannelOrchestrationRuntime
        def agent(db):
            return HarnessGateway(Harness(LLMPlanner(self.model,agent_decisions=True),
                agent_decisions=True,store=HarnessStore(db),model_only_user_ref=self.user,
                model_only_allowed=lambda text:True))
        self.runtime=ChannelOrchestrationRuntime(self.f.f.f.db_path,self.executor,agent,self.f.plan)
        self.addCleanup(self.runtime.close)
        self.cli_adapter=LocalMockAdapter({'owner-cli':self.user},channel='cli')
        self.cli_gateway=self.runtime.gateway(self.db,(self.cli_adapter,),user_ref=self.user)
        self.cli_results=[]
        self.runtime.register_channel('cli',lambda recipient,text:self.cli_results.append((recipient,text)))
        from runtime.conversation.wecom import WeComAdapter
        from runtime.conversation.wecom_callback import WeComCallbackService,WeComCallbackApp,WeComDeliveryStore
        adapter=WeComAdapter(self.f.protocol.config,self.f.outbound)
        self.gateway=self.runtime.gateway(self.db,(adapter,),user_ref=self.user)
        self.runtime.register_channel('wecom',lambda recipient,text:self.f.outbound.send_text(recipient,text))
        self.service=WeComCallbackService(adapter,WeComDeliveryStore(self.f.f.f.db_path),lambda:self.gateway)
        self.app=WeComCallbackApp(self.service)
        self.messages={}
        self.transcript=[]

    def cli(self,text,mid=None):
        payload=dict(sender_ref='owner-cli',conversation_ref='owner-cli',
            text=text,message_id=mid or uuid4().hex,received_at=datetime.now(timezone.utc).isoformat())
        response=self.cli_gateway.receive('cli',payload)
        self.cli_gateway.after_reply('cli',payload,response)
        self.transcript.append(dict(channel='cli',request=text,response=response.text))
        return response

    def phone(self,text,mid=None):
        key=(mid or uuid4().hex,text)
        if key not in self.messages:self.messages[key]=self.f.protocol.callback(text=text,msg_id=key[0],sender='alice')
        query,body=self.messages[key]
        self.assertEqual('200 OK',self.f.protocol.call_app(self.app,'POST',query,body)[0])
        self.service.process_one()
        response=self.f.outbound.calls[-1][1]
        self.transcript.append(dict(channel='wecom',request=text,response=response))
        return response

    def finish(self):
        self.executor.release.set()
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            rows=self.db.execute("SELECT status FROM wecom_deliveries WHERE message_id LIKE 'codex-result-%'").fetchall()
            if rows and all(r[0] in ('sent','unknown') for r in rows):return
            time.sleep(.02)
        self.fail('no terminal completion delivery')

    def test_direct_never_previews_or_executes_codex(self):
        self.model.choice='DIRECT'
        result=self.cli('解释 Codex 和重构方案的区别')
        self.assertIn('可验证',result.text)
        self.assertEqual([],self.executor.calls)
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM codex_executions').fetchone()[0])

    def test_clarify_and_blocked_no_execution(self):
        for choice in ('CLARIFY','BLOCKED'):
            self.model.choice=choice
            reply=self.cli('请处理这件事')
            self.assertIn(reply.status,('waiting_input','blocked'))
            self.assertEqual([],self.executor.calls)

    def test_codex_decision_not_keyword_classifier(self):
        preview=self.cli('按刚才的验收目标落实这项工作')
        self.assertIn('执行预览',preview.text)
        self.assertIn('需要修改',preview.text)
        self.assertEqual([],self.executor.calls)

    def test_cli_background_status_stop_and_at_most_once(self):
        self.cli('落实这个工作')
        start=time.monotonic();reply=self.cli('确认')
        self.assertLess(time.monotonic()-start,3)
        self.assertIn('后台',reply.text)
        self.assertTrue(self.executor.entered.wait(5))
        self.cli('确认')
        self.assertIn('执行',self.cli('现在做到哪里了？').text)
        self.assertIn('停止',self.cli('停止当前任务').text)
        self.finish()
        self.assertEqual(1,len(self.executor.calls))
        self.assertEqual(1,len(self.cli_results))

    def test_wecom_shared_decision_and_result_return(self):
        self.assertIn('执行预览',self.phone('落实这个工作'))
        self.assertIn('后台',self.phone('确认'))
        self.finish()
        self.assertEqual(1,len(self.executor.calls))
        self.assertIn('独立测试',self.f.outbound.calls[-1][1])
        self.assertIn('人工验收',self.f.outbound.calls[-1][1])
        self.assertEqual('planned',self.db.execute('SELECT status FROM personal_goal_tasks WHERE task_id=?',(self.task.task_id,)).fetchone()[0])
        print('SIMULATION_WECOM '+json.dumps(dict(messages=self.transcript,delivery=self.f.outbound.calls[-1][1]),ensure_ascii=False))

    def test_cli_success_delivery(self):
        before=dict(self.db.execute('SELECT status,revision FROM personal_goals WHERE goal_id=?',(self.task.goal_id,)).fetchone())
        self.cli('按验收目标落实这项工作');self.cli('确认');self.finish()
        self.assertEqual(1,len(self.cli_results))
        self.assertIn('独立测试',self.cli_results[0][1])
        self.assertEqual(before,dict(self.db.execute('SELECT status,revision FROM personal_goals WHERE goal_id=?',(self.task.goal_id,)).fetchone()))
        self.assertEqual('planned',self.db.execute('SELECT status FROM personal_goal_tasks WHERE task_id=?',(self.task.task_id,)).fetchone()[0])
        print('SIMULATION_CLI '+json.dumps(dict(messages=self.transcript,delivery=self.cli_results[0][1]),ensure_ascii=False))

    def test_cli_close_stops_worker_and_does_not_replay(self):
        self.cli('落实工作');reply=self.cli('确认')
        self.assertTrue(self.executor.entered.wait(5))
        self.runtime.close()
        self.assertIsNotNone(self.executor.process.poll())
        self.assertEqual(1,self.db.execute('SELECT count(*) FROM codex_executions').fetchone()[0])

    def test_confirmation_in_other_channel_does_not_consume_cli_approval(self):
        self.cli('落实工作');self.phone('确认')
        self.assertEqual([],self.executor.calls)

    def test_duplicate_message_and_confirmation_never_duplicate_execution(self):
        self.phone('落实工作','preview');self.phone('落实工作','preview')
        self.phone('确认','confirm');self.phone('确认','confirm');self.phone('确认')
        self.finish()
        self.assertEqual(1,len(self.executor.calls))
        self.assertEqual(1,sum('独立测试' in text for _,text in self.f.outbound.calls))

    def test_cancel_approval_does_not_start_process(self):
        self.cli('落实工作');self.cli('取消这次待确认操作');self.cli('确认')
        self.assertEqual([],self.executor.calls)

    def session(self,channel='cli'):
        return self.db.execute('SELECT harness_session_ref FROM conversation_sessions WHERE channel=?',(channel,)).fetchone()[0]

    def test_expired_preview_cannot_start(self):
        self.cli('落实工作')
        self.db.execute("UPDATE natural_control_approvals SET expires_at='2000-01-01T00:00:00+00:00'")
        self.assertIn('过期',self.cli('确认').text)
        self.assertEqual([],self.executor.calls)

    def test_goal_version_change_cannot_start(self):
        self.cli('落实工作')
        self.db.execute('UPDATE personal_goals SET revision=revision+1 WHERE goal_id=?',(self.task.goal_id,))
        self.assertIn('状态发生变化',self.cli('确认').text)
        self.assertEqual([],self.executor.calls)

    def test_plan_change_cannot_start(self):
        self.cli('落实工作');self.f.plans[self.task.task_id]['timeout']=31
        self.assertIn('计划发生变化',self.cli('确认').text)
        self.assertEqual([],self.executor.calls)

    def test_preview_sending_or_unknown_never_authorizes(self):
        self.phone('落实工作','preview-delivery')
        for status in ('sending','unknown'):
            self.db.execute('UPDATE wecom_deliveries SET status=? WHERE message_id=?',(status,'preview-delivery'))
            self.assertIn('无法核实',self.phone('确认'))
            self.assertEqual([],self.executor.calls)

    def test_result_unknown_never_resends_on_new_query(self):
        self.cli('落实工作');self.cli('确认')
        attempts=[]
        def fail(recipient,text):attempts.append(text);raise OSError('synthetic uncertain send')
        self.runtime.register_channel('cli',fail)
        self.finish()
        self.assertEqual(1,len(attempts))
        self.assertEqual('unknown',self.db.execute("SELECT status FROM wecom_deliveries WHERE message_id LIKE 'codex-result-%'").fetchone()[0])
        self.cli('测试完成了吗？');self.cli('确认')
        self.assertEqual(1,len(attempts))
        self.assertEqual(1,len(self.executor.calls))

    def test_runtime_test_failure_reported_not_success(self):
        self.executor.mode='test_failure'
        self.cli('落实工作');self.cli('确认');self.finish()
        self.assertIn('失败',self.cli_results[-1][1])
        self.assertNotIn('任务已完成',self.cli_results[-1][1])

    def test_unknown_execution_never_replays(self):
        self.executor.mode='crash'
        self.cli('落实工作');self.cli('确认');self.finish()
        self.assertIn('未知',self.cli_results[-1][1])
        self.cli('确认');self.cli('现在做到哪里了？')
        self.assertEqual(1,len(self.executor.calls))

    def test_restart_does_not_resubmit_consumed_approval(self):
        self.cli('落实工作');self.cli('确认');self.finish()
        self.runtime.close()
        from runtime.conversation.orchestration import ChannelOrchestrationRuntime
        new=ChannelOrchestrationRuntime(self.f.f.f.db_path,self.executor,self.runtime.agent_factory,self.f.plan)
        self.addCleanup(new.close)
        gateway=new.gateway(self.db,(self.cli_adapter,),user_ref=self.user)
        payload=dict(sender_ref='owner-cli',conversation_ref='owner-cli',text='确认',message_id=uuid4().hex,
                     received_at=datetime.now(timezone.utc).isoformat())
        gateway.receive('cli',payload)
        self.assertEqual(1,len(self.executor.calls))
        self.assertEqual(1,self.db.execute('SELECT count(*) FROM codex_executions').fetchone()[0])

    def test_no_history_without_context_grant(self):
        from runtime.scope.store import ScopeStore
        ScopeStore(self.db).select(self.user,None)
        self.model.choice='DIRECT'
        self.cli('第一条非敏感说明');self.cli('请接着说明')
        self.assertEqual([],self.model.calls[-1]['session_context'])
        self.assertNotIn('project_context',self.model.calls[-1])

    def grant_context(self):
        from runtime.conversation.context_access import ConversationAccess,WORKFLOW
        session=self.session();scope=ConversationAccess(self.db).scope(session,self.project.project_id,self.model)
        now=datetime.now(timezone.utc);expires=(now+timedelta(minutes=10)).isoformat()
        self.db.execute('INSERT INTO automation_grants(grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,'
            'status,valid_from_at,expires_at,confirmed_at,created_at,updated_at) VALUES (?,?,?,?,?,\'Asia/Shanghai\',\'active\',?,?,?,?,?)',
            (uuid4().hex,WORKFLOW,self.user,json.dumps(scope),json.dumps(dict(version=1,channels=[])),(now-timedelta(seconds=5)).isoformat(),expires,
             now.isoformat(),now.isoformat(),now.isoformat()))

    def test_authorized_history_and_project_sources_are_scoped(self):
        from runtime.scope.store import ScopeStore
        from runtime.scope.responder import project_model_identity
        self.model.choice='DIRECT';self.cli('本项目的第一条说明')
        self.grant_context()
        scope=ScopeStore(self.db);identity=project_model_identity(self.model)
        code=scope.preview_model_access(self.user,self.project.project_id,identity)
        self.assertTrue(scope.confirm_model_access(self.user,self.project.project_id,identity,code))
        self.cli('请继续分析')
        sent=self.model.calls[-1]
        self.assertTrue(sent['session_context'])
        self.assertEqual(self.project.project_id,sent['project_context']['scope']['project_id'])
        other=scope.create(self.user,'隔离项目B');scope.select(self.user,other.project_id)
        calls=len(self.model.calls)
        self.assertEqual('blocked',self.cli('另一个项目的问题').status)
        self.assertEqual(calls,len(self.model.calls))
        code=scope.preview_model_access(self.user,other.project_id,identity)
        self.assertTrue(scope.confirm_model_access(self.user,other.project_id,identity,code))
        self.assertEqual('completed',self.cli('项目B的独立问题').status)
        self.assertEqual([],self.model.calls[-1]['session_context'])
        self.assertEqual(other.project_id,self.model.calls[-1]['project_context']['scope']['project_id'])
        scope.select(self.user,self.project.project_id)
        self.assertEqual('completed',self.cli('返回项目A继续说明').status)
        self.assertEqual(self.project.project_id,self.model.calls[-1]['project_context']['scope']['project_id'])
        self.assertNotIn('项目B的独立问题',json.dumps(self.model.calls[-1]['session_context'],ensure_ascii=False))

    def test_multiple_pending_actions_do_not_consume_either(self):
        self.cli('落实工作')
        session=self.session();decision=self.cli_gateway.agent.decision_agent
        child=decision.child(session,self.user)
        task=self.db.execute('SELECT task_id FROM harness_tasks WHERE session_id=? ORDER BY rowid DESC',(child,)).fetchone()[0]
        from runtime.approvals.service import ApprovalStore,ActionProposal
        tool=ApprovalStore(self.db).create(self.user,child,task,ActionProposal('calendar.create',{},'synthetic other pending action'))
        response=self.cli('确认')
        self.assertIn('待确认',response.text)
        self.assertEqual('pending',ApprovalStore(self.db).get(tool['approval_id'])['status'])
        self.assertEqual([],self.executor.calls)

    def test_foreground_cli_entry_owns_lifetime_until_eof(self):
        from runtime.cli.__main__ import main
        commands=iter(['落实工作','确认','现在做到哪里了？'])
        def read():
            text=next(commands)
            if text=='现在做到哪里了？':self.assertTrue(self.executor.entered.wait(5))
            return text
        with patch('runtime.cli.__main__.windows_sid',return_value='synthetic-sid'), \
             patch('runtime.cli.__main__.binding',return_value=self.user), \
             patch('builtins.input',side_effect=read),patch('builtins.print'):
            self.assertEqual(0,main(['--db',str(self.f.f.f.db_path),'--binding',str(self.f.root/'not-read.json'),
                                    '--interactive'],channel_runtime=self.runtime))
        self.assertTrue(self.runtime.closed)
        self.assertEqual(1,len(self.executor.calls))
        self.assertIsNotNone(self.executor.process.poll())

    def test_callback_worker_stop_closes_only_owned_runtime(self):
        from runtime.conversation.wecom import WeComAdapter
        service=self.runtime.callback_service(WeComAdapter(self.f.protocol.config,self.f.outbound),user_ref=self.user)
        self.addCleanup(service.stop)
        service.start()
        for message in ('落实工作','确认'):
            query,body=self.f.protocol.callback(text=message,msg_id=uuid4().hex,sender='alice')
            service.accept(query,body);service._queue.join()
        self.assertTrue(self.executor.entered.wait(5))
        service.stop()
        self.assertTrue(self.runtime.closed)
        self.assertIsNotNone(self.executor.process.poll())

    def test_lost_worker_stays_unknown_across_restart(self):
        self.cli('落实工作')
        with patch.object(self.runtime.service.pool,'submit',side_effect=RuntimeError('synthetic schedule failure')):
            response=self.cli('确认')
        self.assertIn('状态未知',response.text)
        self.runtime.close()
        from runtime.conversation.orchestration import ChannelOrchestrationRuntime
        new=ChannelOrchestrationRuntime(self.f.f.f.db_path,self.executor,self.runtime.agent_factory,self.f.plan)
        self.addCleanup(new.close)
        gateway=new.gateway(self.db,(self.cli_adapter,),user_ref=self.user)
        for message in ('现在做到哪里了？','确认'):
            response=gateway.receive('cli',dict(sender_ref='owner-cli',conversation_ref='owner-cli',text=message,
                message_id=uuid4().hex,received_at=datetime.now(timezone.utc).isoformat()))
            self.assertIn('未知',response.text)
        self.assertEqual([],self.executor.calls)
        self.assertEqual(1,self.db.execute('SELECT count(*) FROM codex_executions').fetchone()[0])

    def test_collection_failure_returns_unknown_not_success(self):
        self.cli('落实工作');self.cli('确认')
        with patch.object(self.runtime.service,'collect_result',side_effect=ValueError('synthetic evidence mismatch')):
            self.finish()
        self.assertEqual(1,len(self.cli_results))
        self.assertIn('状态未知',self.cli_results[0][1])
        self.assertIn('证据缺失或未通过',self.cli_results[0][1])
        self.assertNotIn('执行已返回',self.cli_results[0][1])
        self.assertEqual('planned',self.db.execute('SELECT status FROM personal_goal_tasks WHERE task_id=?',(self.task.task_id,)).fetchone()[0])

    def test_three_cancel_intents_are_separate(self):
        self.cli('落实工作')
        handoff=self.db.execute('SELECT handoff_id,status FROM agent_handoffs WHERE task_id=?',(self.task.task_id,)).fetchone()
        self.assertIn('先明确取消',self.cli('取消当前委派').text)
        self.cli('取消这次待确认操作')
        self.assertEqual(handoff['status'],self.db.execute('SELECT status FROM agent_handoffs WHERE handoff_id=?',(handoff['handoff_id'],)).fetchone()[0])
        preview=self.cli('取消当前委派')
        self.assertIn('拟取消',preview.text)
        self.assertNotIn(handoff['handoff_id'][:8],preview.text)
        self.cli('确认')
        self.assertEqual('cancelled',self.db.execute('SELECT status FROM agent_handoffs WHERE handoff_id=?',(handoff['handoff_id'],)).fetchone()[0])
        self.assertEqual([],self.executor.calls)

    def test_cancel_handoff_during_run_does_not_stop_process(self):
        self.cli('落实工作');self.cli('确认')
        self.assertTrue(self.executor.entered.wait(5))
        before=len(self.model.calls)
        self.assertIn('先说',self.cli('取消当前委派').text)
        self.assertIsNone(self.executor.process.poll())
        self.assertEqual(before,len(self.model.calls))
        self.cli('停止当前任务');self.finish()

    def test_non_mock_or_second_model_route_is_rejected_before_calls(self):
        self.model.is_mock=False
        with self.assertRaises(ValueError):
            self.runtime.gateway(self.db,(self.cli_adapter,),user_ref=self.user)
        self.assertEqual([],self.model.calls)
        self.model.is_mock=True
        original=self.runtime.agent_factory
        def other_route(db):
            agent=original(db);agent.harness.planner.independent_response_model=Model()
            return agent
        self.runtime.agent_factory=other_route
        with self.assertRaises(ValueError):
            self.runtime.gateway(self.db,(self.cli_adapter,),user_ref=self.user)
        self.assertEqual([],self.model.calls)

    def test_full_decision_and_preview_cannot_be_truncated_into_authorization(self):
        self.model.reason='需'*299
        response=self.cli('落实工作')
        self.assertEqual('invalid',response.execution_context.get('kind'))
        self.assertIn('不能确认截断',response.text)
        self.cli('确认')
        self.assertEqual([],self.executor.calls)


if __name__=='__main__':unittest.main()
