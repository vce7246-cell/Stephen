"""Local routing regressions; all identities, providers and SQLite data are synthetic."""
import copy
import json
import unittest
from uuid import uuid4

import tests.runtime.test_unified_conversation as base
from runtime.conversation.control import control_gateway
from runtime.conversation.adapter import LocalMockAdapter
from runtime.harness.service import Harness
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.harness.response_access import PersonalPrimaryAccess

SECOND = '我想做一个既能帮我管理个人事务，又能指挥 Codex 和 Claude Code 开发项目的个人助手。但是现在功能越来越多，我有点不知道应该优先做好哪些事情。'


class Model(base.Model):
    def __init__(self):
        super().__init__()
        self.intents=[]
        self.intent={'intent':'other','reference':'','value':'','criteria':''}

    def complete_control_intent(self,request):
        self.intents.append(copy.deepcopy(request))
        return json.dumps(self.intent)


class DialogueControlRoutingTests(unittest.TestCase):
    def setUp(self):
        self.f=base.UnifiedConversationTests()
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.db,self.user=self.f.db,self.f.user
        self.f.model=self.model=Model()

    def chat(self,text):
        count=len(self.model.responses)
        intents=len(self.model.intents)
        result=self.f.send(text)
        self.assertEqual('completed',result.status,result.text)
        self.assertEqual(count+1,len(self.model.responses))
        self.assertEqual(intents,len(self.model.intents),'discussion must not call ControlIntent')
        return result

    def goal(self):
        goals=GoalStore(self.db)
        goal=goals.create(self.user,'学习计划')
        for field,value in (('success_criteria','完成说明'),('deadline_note','无期限'),('review_rhythm','手动')):
            goals.set_field(self.user,goal.goal_id[:8],field,value)
        goals.confirm(self.user,goal.goal_id[:8])
        return goals,goal

    def test_owner_second_message_is_one_response_with_authorized_history(self):
        self.f.context_consent();self.chat('你好，我想理清一个想法')
        self.chat(SECOND)
        self.assertIn('理清一个想法',str(self.model.responses[-1]['session_context']))
        self.assertEqual([],self.model.responses[-1]['capability_context'])
        self.assertFalse(self.model.responses[-1]['previous_tool_summaries'])
        self.assertNotIn('retrieved_memory',self.model.responses[-1])
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0])

    def test_mentions_codex_and_claude_are_not_commands(self):
        self.chat('Codex 和 Claude Code 是我在考虑的开发助手。')

    def test_mentions_projects_and_tasks_are_not_commands(self):
        self.chat('我的项目和任务越来越多，我有些困惑。')

    def test_general_capability_comparison_is_not_a_scoped_query(self):
        self.chat('Codex 和 Claude Code 在开发项目时有哪些区别？')

    def test_now_is_ordinary_dialogue(self):
        self.chat('现在我想先聊聊自己的想法。')

    def test_recent_and_today_are_not_alone_tool_requests(self):
        self.chat('最近我很忙，今天想聊聊如何保持专注。')

    def test_previous_and_next_are_ordinary_followups(self):
        self.f.context_consent();self.chat('我倾向先把体验做好')
        self.chat('刚才说的思路，接下来可以怎么展开？')
        self.assertIn('体验做好',str(self.model.responses[-1]['session_context']))

    def test_discussing_task_creation_does_not_preview_or_create(self):
        self.chat('请解释如何创建任务，以及这种交互应该怎样设计。')
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM natural_control_approvals').fetchone()[0])

    def test_discussing_execution_and_confirmation_does_not_execute(self):
        self.chat('我们聊聊为什么执行任务前需要确认授权。')

    def test_discussing_goal_progress_is_not_goal_selection(self):
        self.chat('我想讨论目标进度应该如何表达，而不是查询某个目标。')

    def test_next_step_advice_does_not_create_a_goal(self):
        self.chat('接下来我想先整理思路，你有什么建议？')
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0])

    def test_discussion_with_tool_nouns_does_not_read_tools(self):
        self.chat('请解释邮件搜索和日程提醒的交互应该如何设计。')

    def test_denied_action_discussion_does_not_generate_write_preview(self):
        self.chat('不要创建任务，我们只聊聊任务系统的设计。')
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM natural_control_approvals').fetchone()[0])

    def test_cli_and_wecom_share_same_discussion_route_and_reply(self):
        cli=self.chat(SECOND)
        gateway=control_gateway(self.db,(LocalMockAdapter({'phone':self.user},channel='wecom'),),
                                response_model=self.model,user_ref=self.user)
        mobile=gateway.receive('wecom',{'message_id':uuid4().hex,'sender_ref':'phone','conversation_ref':'phone',
                                      'text':SECOND,'received_at':'2026-11-17T00:00:00+00:00'})
        self.assertEqual('completed',mobile.status)
        self.assertEqual(cli.text,mobile.text)
        self.assertEqual(2,len(self.model.responses));self.assertEqual([],self.model.intents)

    def test_no_history_grant_does_not_send_prior_dialogue(self):
        self.chat('我希望先做好体验');self.chat(SECOND)
        self.assertEqual([],self.model.responses[-1]['session_context'])

    def test_expired_history_grant_does_not_send_prior_dialogue(self):
        self.f.context_consent();self.chat('我希望先做好体验')
        self.db.execute("UPDATE automation_grants SET expires_at='2000-01-01T00:00:00+00:00'")
        self.chat(SECOND)
        self.assertEqual([],self.model.responses[-1]['session_context'])

    def test_revoked_primary_permission_never_calls_model(self):
        PersonalPrimaryAccess(self.db).disable(self.user)
        self.assertNotEqual('completed',self.f.send(SECOND).status)
        self.assertEqual([],self.model.responses);self.assertEqual([],self.model.intents)

    def test_mode_switch_still_requires_same_session_confirmation(self):
        project=self.f.project('甲')
        reply=self.f.send('请切回个人模式')
        self.assertIn('确认',reply.text)
        self.assertNotRegex(reply.text, r'确认操作 [0-9a-f]{8}')
        self.assertEqual(project.project_id,self.f.store.current(self.user).project_id)
        self.assertEqual('completed',self.f.confirm(reply).status)
        self.assertIsNone(self.f.store.current(self.user))

    def test_explicit_task_creation_still_previews_then_confirms(self):
        goals,goal=self.goal()
        self.model.intent={'intent':'task_create','reference':goal.goal_id[:8],
                           'value':'整理验收材料','criteria':'检查说明'}
        reply=self.f.send('给学习计划加任务整理验收材料，以检查说明为标准')
        self.assertIn('确认',reply.text)
        self.assertNotRegex(reply.text, r'确认操作 [0-9a-f]{8}')
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM personal_goal_tasks').fetchone()[0])
        self.assertEqual('completed',self.f.confirm(reply).status)
        self.assertEqual(1,self.db.execute('SELECT count(*) FROM personal_goal_tasks').fetchone()[0])

    def test_explicit_task_start_never_runs_without_confirmation(self):
        goals,goal=self.goal();tasks=GoalTaskStore(self.db,goals)
        task=tasks.create(self.user,goal.goal_id[:8],'整理材料','人工检查')
        self.model.intent={'intent':'task_start','reference':task.task_id[:8],'value':'','criteria':''}
        reply=self.f.send('请开始整理材料这个任务')
        self.assertIn('确认',reply.text)
        self.assertNotRegex(reply.text, r'确认操作 [0-9a-f]{8}')
        self.assertEqual('planned',tasks.get(self.user,task.task_id[:8]).status)
        self.assertEqual([],self.model.responses)

    def test_ambiguous_action_asks_for_clarification_without_writing(self):
        self.model.intent={'intent':'mutation','reference':'','value':'','criteria':''}
        reply=self.f.send('帮我处理一下这个任务')
        self.assertEqual('waiting_input',reply.status)
        self.assertNotIn('确认操作 ',reply.text)
        self.assertEqual([],self.model.responses)
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM personal_goal_tasks').fetchone()[0])

    def test_compound_discussion_and_action_cannot_bypass_control(self):
        self.model.intent={'intent':'mutation','reference':'','value':'','criteria':''}
        reply=self.f.send('先解释任务依赖，再创建一个任务')
        self.assertEqual('waiting_input',reply.status)
        self.assertEqual([],self.model.responses)

    def test_real_tool_requests_stay_out_of_ordinary_response(self):
        for request in ('现在查我的邮件','查今天的日程','搜索最新新闻','现在发送邮件给同事'):
            with self.subTest(request=request):
                self.assertFalse(Harness.ordinary_response_allowed(request))
                self.assertNotEqual('completed',self.f.send(request).status)
        self.assertEqual([],self.model.responses)

    def test_unapproved_project_execution_command_still_rejected(self):
        self.f.project('甲')
        with self.assertRaises(ValueError):self.f.send('执行项目任务 '+'a'*32)
        self.assertEqual([],self.model.responses);self.assertEqual([],self.model.intents)

    def test_full_harness_discussion_does_not_run_matching_research_tool(self):
        import tests.runtime.test_conversation_quality as quality
        fixture=quality.ConversationQualityTests();fixture.setUp();self.addCleanup(fixture.tearDown)
        model=quality.DirectModel();gateway,_=fixture._gateway(model)
        reply=gateway.receive('local',fixture._message('请解释最近AI更新的搜索交互应该如何设计','discuss-research'))
        self.assertEqual('completed',reply.status)
        self.assertEqual((1,0),(model.direct_calls,model.plan_calls))
        self.assertEqual([],fixture.public.calls)

    def test_actual_wecom_protocol_discussion_preserves_its_own_history(self):
        import base64
        from datetime import datetime,timezone
        from runtime.conversation.wecom import WeComAdapter,WeComConfig,VerifiedWeComText
        from runtime.conversation.business import business_gateway
        config=WeComConfig('synthetic',1,'synthetic',base64.b64encode(b'x'*32).decode().rstrip('='),'synthetic',{'phone':self.user})
        gateway=business_gateway(self.db,(WeComAdapter(config,None),),user_ref=self.user,response_model=self.model)
        def send(text):
            return gateway.receive('wecom',VerifiedWeComText(uuid4().hex,'phone',text,datetime.now(timezone.utc).isoformat()))
        pending=send('开启连续对话')
        self.assertNotRegex(pending.text, r'确认操作 [0-9a-f]{8}')
        self.assertEqual('completed',send('确认').status)
        send('我想先改善体验')
        self.assertEqual('completed',send(SECOND).status)
        self.assertIn('改善体验',str(self.model.responses[-1]['session_context']))
        self.assertEqual([],self.model.intents)

