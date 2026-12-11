"""F01/F02 regression contracts, using only the existing temporary Mock fixture."""
import json
import unittest
from unittest.mock import patch

from runtime.harness import Harness
from runtime.scope.store import ScopeStore
from runtime.scope.responder import project_model_identity
from runtime.conversation.context_access import ConversationAccess
from tests.runtime import test_unified_agent_orchestration as phase2


class AgentDecisionRemediationTests(unittest.TestCase):
    def setUp(self):
        self.f=phase2.UnifiedChannelTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.db,self.user,self.project,self.model=self.f.db,self.f.user,self.f.project,self.f.model
        self.scope=ScopeStore(self.db)
        self.grant_project(self.project.project_id)
        self.responses=[]
        original=self.model.complete_response
        def respond(request):
            self.responses.append(request)
            return original(request)
        self.model.complete_response=respond

    def grant_project(self,project):
        identity=project_model_identity(self.model)
        code=self.scope.preview_model_access(self.user,project,identity)
        self.assertTrue(self.scope.confirm_model_access(self.user,project,identity,code))

    def seed_history(self):
        self.model.choice='DIRECT'
        self.assertEqual('completed',self.f.cli('项目A的既有非敏感说明').status)
        self.f.grant_context()
        self.assertEqual('completed',self.f.cli('继续整理项目A的说明').status)
        self.assertTrue(self.model.calls[-1]['session_context'])

    def revoke(self):
        self.assertTrue(self.scope.disable_model_access(self.user,self.project.project_id))

    def test_revoked_parent_blocks_planner_despite_live_session_grant(self):
        self.seed_history();self.revoke()
        self.assertTrue(ConversationAccess(self.db).active(self.user,self.f.session(),self.project.project_id,self.model))
        count=len(self.model.calls);responses=len(self.responses)
        result=self.f.cli('继续之前的项目说明')
        self.assertEqual('blocked',result.status)
        self.assertEqual(count,len(self.model.calls))
        self.assertEqual(responses,len(self.responses))
        self.assertEqual([],self.f.executor.calls)

    def test_revoked_parent_blocks_session_restoration(self):
        self.seed_history();self.revoke()
        self.f.cli_gateway=self.f.runtime.gateway(self.db,(self.f.cli_adapter,),user_ref=self.user)
        with patch.object(Harness,'restore_dialogue',autospec=True) as restore:
            self.f.cli('恢复项目对话')
            restore.assert_not_called()

    def test_revocation_during_planning_blocks_response_and_preview(self):
        self.seed_history();responses=len(self.responses)
        original=self.model.complete_plan
        def propose(request):
            raw=original(request);self.revoke();return raw
        self.model.complete_plan=propose
        result=self.f.cli('请继续说明')
        self.assertEqual('blocked',result.status)
        self.assertEqual(responses,len(self.responses))
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM codex_executions').fetchone()[0])

    def test_revocation_during_response_does_not_deliver_answer(self):
        self.seed_history();original=self.model.complete_response
        def respond(request):
            raw=original(request);self.revoke();return raw
        self.model.complete_response=respond
        self.assertEqual('blocked',self.f.cli('继续说明').status)

    def test_codex_plan_cannot_preview_after_parent_revoked_during_planning(self):
        self.seed_history();self.model.choice='CODEX';original=self.model.complete_plan
        def propose(request):
            raw=original(request);self.revoke();return raw
        self.model.complete_plan=propose
        self.assertEqual('blocked',self.f.cli('落实这项工作').status)
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM natural_control_approvals WHERE command LIKE '执行Codex任务：%'").fetchone()[0])
        self.assertEqual([],self.f.executor.calls)

    def test_revocation_during_restoration_blocks_planner(self):
        self.seed_history();count=len(self.model.calls)
        with patch.object(Harness,'restore_dialogue',autospec=True,side_effect=lambda *args:self.revoke()):
            self.assertEqual('blocked',self.f.cli('恢复项目说明').status)
        self.assertEqual(count,len(self.model.calls))

    def test_context_revoked_during_plan_not_reused_for_response(self):
        self.seed_history();original=self.model.complete_plan
        def propose(request):
            raw=original(request)
            ConversationAccess(self.db).disable(self.user,self.f.session(),self.project.project_id)
            return raw
        self.model.complete_plan=propose
        self.assertEqual('completed',self.f.cli('请作简短说明').status)
        self.assertEqual([],self.responses[-1]['session_context'])

    def test_revoked_project_does_not_block_other_project_or_personal(self):
        self.seed_history()
        other=self.scope.create(self.user,'项目B');self.scope.select(self.user,other.project_id)
        self.grant_project(other.project_id);self.revoke()
        self.assertEqual('completed',self.f.cli('项目B的独立说明').status)
        self.assertEqual(other.project_id,self.model.calls[-1]['project_context']['scope']['project_id'])
        self.scope.select(self.user,None)
        self.assertEqual('completed',self.f.cli('写一段非敏感介绍').status)
        self.assertNotIn('project_context',self.model.calls[-1])

    def test_missing_parent_authorization_blocks_before_first_call(self):
        self.revoke();self.model.choice='DIRECT'
        self.assertEqual('blocked',self.f.cli('这段项目介绍如何表达').status)
        self.assertEqual([],self.model.calls)
        self.assertEqual([],self.responses)

    def test_readme_writing_is_decided_direct_before_task_keywords(self):
        self.model.choice='DIRECT'
        count=self.db.execute('SELECT count(*) FROM personal_goal_tasks').fetchone()[0]
        result=self.f.cli('帮我编写一段 README 项目介绍，不修改文件')
        self.assertEqual('direct',(result.execution_context or {}).get('decision'))
        self.assertIsNone(result.task_draft)
        self.assertEqual(1,len(self.model.calls))
        self.assertEqual(count,self.db.execute('SELECT count(*) FROM personal_goal_tasks').fetchone()[0])
        self.assertEqual([],self.f.executor.calls)

    def test_wecom_writing_uses_same_main_decision(self):
        self.model.choice='DIRECT'
        text=self.f.phone('帮我编写一段 README 项目介绍，不修改文件')
        self.assertIn('我直接完成',text)
        self.assertEqual(1,len(self.model.calls))
        self.assertEqual([],self.f.executor.calls)

    def test_file_change_can_be_clarified_by_main_planner(self):
        self.model.choice='CLARIFY'
        result=self.f.cli('帮我修改页面按钮，增加一个功能')
        self.assertEqual(1,len(self.model.calls))
        self.assertEqual('needs_input',(result.execution_context or {}).get('decision'))
        self.assertIsNone(result.task_draft)

    def test_pending_task_draft_does_not_capture_new_direct_writing(self):
        self.f.cli('帮我创建一个任务：核对 README')
        self.model.choice='DIRECT'
        result=self.f.cli('帮我编写一段 README 项目介绍，不修改文件')
        self.assertEqual('direct',(result.execution_context or {}).get('decision'))
        self.assertIsNone(result.task_draft)

    def test_codex_can_continue_existing_task_clarifications_after_decision(self):
        self.model.choice='CODEX'
        self.f.cli('帮我修改 README 文件中的介绍')
        self.assertIn('怎样判断',self.f.cli('仅修改 README.md，不改其他文件').text)
        result=self.f.cli('验收标准：离线链接检查通过，不访问网络')
        self.assertEqual('ready',result.task_draft['status'])
        self.assertEqual(3,len(self.model.calls))
        self.assertEqual([],self.f.executor.calls)

    def test_codex_decision_precedes_task_dialogue_for_new_file_work(self):
        self.model.choice='CODEX'
        result=self.f.cli('帮我修改 README 文件中的介绍')
        self.assertEqual(1,len(self.model.calls))
        self.assertIsNotNone(result.task_draft)
        self.assertEqual('clarifying',result.task_draft['status'])
        self.assertEqual([],self.f.executor.calls)

    def test_explicit_task_creation_keeps_control_fast_path(self):
        self.model.choice='BLOCKED'
        result=self.f.cli('帮我创建一个任务：核对 README')
        self.assertIsNotNone(result.task_draft)
        self.assertEqual([],self.model.calls)
        self.assertEqual([],self.f.executor.calls)

    def test_confirmation_and_cancel_do_not_need_planner(self):
        self.model.choice='CODEX';self.f.cli('落实这项工作')
        count=len(self.model.calls)
        self.f.cli('取消这次待确认操作');self.f.cli('确认')
        self.assertEqual(count,len(self.model.calls))
        self.assertEqual([],self.f.executor.calls)

    def test_direct_writing_does_not_get_blocked_by_pending_execution_keywords(self):
        self.model.choice='CODEX';self.f.cli('落实这项工作')
        before=dict(self.db.execute('SELECT * FROM natural_control_approvals WHERE session_id=?',(self.f.session(),)).fetchone())
        self.model.choice='DIRECT'
        result=self.f.cli('帮我编写一段 README 项目介绍，不修改文件')
        self.assertEqual('direct',(result.execution_context or {}).get('decision'))
        self.assertEqual(before,dict(self.db.execute('SELECT * FROM natural_control_approvals WHERE session_id=?',(self.f.session(),)).fetchone()))
        self.assertEqual([],self.f.executor.calls)
        self.f.cli('取消')

    def test_codex_new_task_cannot_replace_pending_execution(self):
        self.model.choice='CODEX';self.f.cli('落实这项工作')
        before=dict(self.db.execute('SELECT * FROM natural_control_approvals WHERE session_id=?',(self.f.session(),)).fetchone())
        result=self.f.cli('帮我修改 README 文件中的介绍')
        self.assertEqual(before,dict(self.db.execute('SELECT * FROM natural_control_approvals WHERE session_id=?',(self.f.session(),)).fetchone()))
        self.assertIsNone(result.task_draft)
        self.assertIn('待确认',result.text)
        self.assertEqual([],self.f.executor.calls)

    def test_mode_control_keeps_original_preview_and_confirmation(self):
        self.assertIn('拟切换',self.f.cli('返回个人模式').text)
        self.assertIsNotNone(self.scope.current(self.user))
        self.f.cli('确认')
        self.assertIsNone(self.scope.current(self.user))
        self.assertEqual([],self.model.calls)

    def bind_project_tool(self, proposal, revoke_during_plan):
        from unittest.mock import Mock
        from runtime.harness import LLMPlanner, HarnessGateway, HarnessStore
        if proposal:
            from tests.runtime.test_approvals import ApprovalTests
            from runtime.approvals.fake_action import FakeActionCapability
            from runtime.database.repositories import Repository
            fixture=ApprovalTests();fixture.setUp();self.addCleanup(fixture.tearDown)
            fixture.db.execute('UPDATE automation_grants SET user_ref=?',(self.user,))
            capability=FakeActionCapability(Repository(fixture.db),self.user,'fake-grant',
                fixture.provider,clock=lambda:fixture.now)
            binding={'approval_actions':(capability,)}
            method='propose';choice='fake_action.create'
            text='创建测试动作：项目授权复核';effects=fixture.provider.calls
        else:
            fixture=phase2.tools.HarnessTests();fixture.setUp();self.addCleanup(fixture.tearDown)
            from runtime.ai_research import AIResearchCapability, ResearchConnection
            from runtime.database.repositories import Repository
            fixture.db.execute('UPDATE automation_grants SET user_ref=?',(self.user,))
            capability=AIResearchCapability(Repository(fixture.db),
                ResearchConnection(self.user,'grant','Asia/Shanghai'),fixture.public,
                clock=lambda:phase2.tools.NOW)
            binding={'ai_research':capability}
            method='ask';choice='ai_research.search'
            text='今天AI领域有什么更新';effects=fixture.public.calls
        spy=Mock(wraps=getattr(capability,method));setattr(capability,method,spy)
        self.assertTrue(capability.grants.active())
        self.model.choice=choice
        original=self.model.complete_plan
        def plan(request):
            if request['previous_tool_summaries']:
                self.model.choice='finish'
            raw=original(request)
            if revoke_during_plan and not request['previous_tool_summaries']:
                self.assertEqual(self.project.project_id,
                    request['project_context']['scope']['project_id'])
                self.revoke()
                self.assertTrue(capability.grants.active())
            return raw
        self.model.complete_plan=plan
        def agent(db):
            return HarnessGateway(Harness(LLMPlanner(self.model,agent_decisions=True),
                agent_decisions=True,store=HarnessStore(db),**binding))
        self.f.runtime.agent_factory=agent
        self.f.cli_gateway=self.f.runtime.gateway(self.db,(self.f.cli_adapter,),user_ref=self.user)
        return capability,spy,text,effects

    def assert_revoked_tool_is_blocked(self, proposal):
        capability,spy,text,effects=self.bind_project_tool(proposal,True)
        tables=('approval_requests','natural_control_approvals','codex_executions')
        before={t:self.db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in tables}
        result=self.f.cli(text)
        self.assertEqual('blocked',result.status)
        self.assertEqual(1,len(self.model.calls))
        self.assertTrue(capability.grants.active())
        spy.assert_not_called()
        self.assertEqual([],effects)
        self.assertEqual(before,{t:self.db.execute('SELECT count(*) FROM '+t).fetchone()[0]
                                 for t in tables})
        self.assertEqual([],self.f.executor.calls)

    def test_r01_revocation_during_planner_blocks_tool_ask(self):
        self.assert_revoked_tool_is_blocked(False)

    def test_r01_revocation_during_planner_blocks_tool_proposal_and_approval(self):
        self.assert_revoked_tool_is_blocked(True)

    def test_r01_current_parent_allows_tool_ask(self):
        capability,spy,text,effects=self.bind_project_tool(False,False)
        result=self.f.cli(text)
        self.assertEqual('completed',result.status)
        self.assertEqual('tool',result.execution_context['decision'])
        spy.assert_called_once_with(text)
        self.assertTrue(capability.grants.active())
        self.assertTrue(effects)
        self.assertEqual([],self.f.executor.calls)

    def test_r01_current_parent_allows_proposal_but_requires_confirmation(self):
        capability,spy,text,effects=self.bind_project_tool(True,False)
        result=self.f.cli(text)
        self.assertEqual('waiting_input',result.status)
        spy.assert_called_once_with(text)
        self.assertTrue(capability.grants.active())
        row=self.db.execute('SELECT * FROM approval_requests').fetchone()
        self.assertEqual('pending',row['status'])
        self.assertEqual('fake_action.create',row['action_name'])
        self.assertEqual([],effects)
        self.assertEqual([],self.f.executor.calls)

    def assert_ordinary_goal_words_reach_planner(self, text, phone=False):
        self.model.choice='DIRECT'
        tables=('personal_goals','natural_control_approvals')
        before={t:self.db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in tables}
        if phone:
            self.assertIn('我直接完成',self.f.phone(text))
        else:
            result=self.f.cli(text)
            self.assertEqual('direct',(result.execution_context or {}).get('decision'))
        self.assertEqual(1,len(self.model.calls))
        self.assertEqual(before,{t:self.db.execute('SELECT count(*) FROM '+t).fetchone()[0]
                                 for t in tables})
        self.assertEqual([],self.f.executor.calls)

    def test_r02_ordinary_learning_prose_reaches_planner(self):
        self.assert_ordinary_goal_words_reach_planner('帮我编写一份每周学习计划文案')

    def test_r02_ordinary_learning_arrangement_reaches_planner(self):
        self.assert_ordinary_goal_words_reach_planner('帮我整理一份下个月的学习安排')

    def test_r02_wecom_ordinary_goal_words_reach_same_planner(self):
        self.assert_ordinary_goal_words_reach_planner('帮我编写一份每周学习计划文案',phone=True)

    def test_r02_explicit_goal_creation_still_requires_confirmation(self):
        before=self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0]
        result=self.f.cli('创建目标：每周学习安排')
        self.assertEqual('waiting_input',result.status)
        self.assertEqual(before,self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0])
        row=self.db.execute("SELECT * FROM natural_control_approvals WHERE status='pending'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual('创建目标：每周学习安排',row['command'])
        self.assertEqual([],self.model.calls)
        self.f.cli('确认')
        self.assertEqual(before+1,self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0])
        self.assertEqual('draft',self.db.execute("SELECT status FROM personal_goals WHERE title='每周学习安排'").fetchone()[0])
        self.assertEqual([],self.model.calls)
        self.assertEqual([],self.f.executor.calls)

    def test_r02_explicit_goal_preview_can_be_cancelled_without_planner(self):
        before=self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0]
        self.f.cli('创建目标：每周学习安排')
        self.f.cli('取消')
        self.assertEqual(before,self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0])
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM natural_control_approvals WHERE status='pending'").fetchone()[0])
        self.assertEqual([],self.model.calls)
        self.assertEqual([],self.f.executor.calls)
