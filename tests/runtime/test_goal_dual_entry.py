"""Natural Goal interaction over authenticated CLI and simulated WeCom."""

import re
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from unittest.mock import patch

from runtime.cli.__main__ import execute, preview_control
from runtime.cli.state import control_revision
from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.control import control_gateway
from runtime.goals.store import GoalStore
from runtime.scope.store import ScopeStore
from tests.runtime.test_goal_followup_notifications import GoalFollowupTests


class GoalDualEntryTests(unittest.TestCase):
    def setUp(self):
        self.f=GoalFollowupTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.db=self.f.db;self.user='user-a';self.sender='S-1-5-21-123-456-789-1001'
        self.goals=self.f.fixture.goals;self.gid=self.f.fixture.short_id
        self.title=self.goals.get(self.user,self.gid).title
        self.mobile=control_gateway(self.db,(LocalMockAdapter({'phone':self.user},channel='wecom'),))

    def phone(self,text,room='goal-room',mid=None):
        return self.mobile.receive('wecom',dict(message_id=mid or uuid4().hex,sender_ref='phone',
            conversation_ref=room,text=text,received_at=datetime.now(timezone.utc).isoformat()))

    def cli(self,text):
        return execute(self.db,self.user,self.sender,text,None,None)[0]

    def code(self,result):
        found=re.search(r'确认操作 ([0-9a-f]{8})',result.text)
        self.assertIsNotNone(found,result.text)
        return found[1]

    def cli_confirm(self,code,key=None):
        command='确认操作 '+code
        mode,scope,state,target=preview_control(self.db,self.user,command)
        return execute(self.db,self.user,self.sender,command,key or uuid4().hex,command,
                       expected_mode=scope,expected_state=state)[0]

    def test_natural_title_query_reads_same_goal_in_both_entries(self):
        for response in (self.phone(self.title+'的进展怎么样'),self.cli('看看'+self.title+'的状态')):
            self.assertEqual('completed',response.status)
            self.assertIn(self.gid,response.text);self.assertIn('完成标准',response.text)

    def test_progress_blocker_and_next_action_show_original_review(self):
        self.f.agent.failure='provider';result=self.f.review()
        response=self.phone(self.title+'哪里卡住了，下一步做什么')
        self.assertIn(result['run_id'],response.text);self.assertIn('provider_unavailable',response.text)
        self.assertIn('下一步',self.cli('查看'+self.title+'的阻碍').text)

    def test_canonical_read_establishes_session_focus_for_pronouns(self):
        self.phone('目标详情 '+self.gid)
        response=self.phone('这个目标的证据和材料给我看看')
        self.assertEqual('completed',response.status);self.assertIn(self.gid,response.text)

    def test_pause_has_goal_revision_and_impact_preview_before_confirmation(self):
        preview=self.phone('请先暂停'+self.title)
        self.code(preview);self.assertEqual('waiting_input',preview.status)
        self.assertIn(self.gid,preview.text);self.assertIn('修订',preview.text)
        self.assertIn('通知',preview.text)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)
        response=self.phone('确认')
        self.assertEqual('completed',response.status);self.assertEqual('paused',self.goals.get(self.user,self.gid).status)
        self.assertIn('已暂停',self.cli('看看'+self.title+'的进度').text)

    def test_cli_natural_mutation_uses_existing_two_step_confirmation(self):
        preview=self.cli('暂停'+self.title)
        code=self.code(preview)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)
        result=self.cli_confirm(code)
        self.assertEqual('completed',result.status)
        self.assertIn('已暂停',self.phone(self.title+'的状态').text)

    def test_continue_paused_goal_previews_resume_without_reauthorizing(self):
        self.goals.pause(self.user,self.gid)
        self.phone('目标详情 '+self.gid)
        proposal=self.phone('继续推进这个目标吧');self.code(proposal)
        self.assertIn('恢复',proposal.text);self.assertIn('授权',proposal.text)
        self.assertEqual('paused',self.goals.get(self.user,self.gid).status)
        result=self.phone('确认')
        self.assertEqual('completed',result.status)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)
        self.assertEqual('revoked',self.f.fixture.reviews.authorization(self.user,self.gid)['status'])

    def test_continue_active_goal_clarifies_without_starting_execution(self):
        self.phone('目标详情 '+self.gid)
        result=self.phone('继续推进这个目标')
        self.assertEqual('waiting_input',result.status)
        self.assertIn('下一步',result.text)
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM workflow_runs').fetchone()[0])
        self.assertIsNone(re.search(r'确认操作 [0-9a-f]{8}',result.text))

    def test_immediate_review_request_cannot_bypass_grant_or_budget(self):
        result=self.phone('请立即复查'+self.title)
        self.assertEqual('waiting_input',result.status)
        self.assertIn('授权',result.text)
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM workflow_runs').fetchone()[0])

    def test_multiple_goals_require_clarification_without_selecting_first(self):
        self.goals.create(self.user,'另一个长期目标')
        response=self.phone('我的目标进展怎么样')
        self.assertEqual('waiting_input',response.status);self.assertIn('哪',response.text)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)

    def test_name_collision_requires_clarification(self):
        self.goals.create(self.user,self.title)
        result=self.phone('暂停'+self.title)
        self.assertEqual('waiting_input',result.status)
        self.assertNotIn('确认操作',result.text)

    def test_pronoun_without_prior_focus_does_not_pick_even_a_single_goal(self):
        response=self.phone('暂停这个目标')
        self.assertEqual('waiting_input',response.status)
        self.assertNotIn('确认操作',response.text)
        self.assertIn('名称',response.text)

    def test_pronoun_focus_is_not_shared_between_channels_or_rooms(self):
        self.phone('目标详情 '+self.gid)
        self.assertNotIn('确认操作',self.cli('暂停这个目标').text)
        self.assertNotIn('确认操作',self.phone('暂停这个目标',room='another-room').text)

    def test_cross_channel_confirmation_cannot_consume_phone_preview(self):
        code=self.code(self.phone('暂停'+self.title))
        self.assertEqual('waiting_input',self.cli_confirm(code).status)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)
        self.assertEqual('completed',self.phone('确认').status)

    def test_cross_room_confirmation_is_rejected(self):
        code=self.code(self.phone('暂停'+self.title))
        response=self.phone('确认操作 '+code,room='other-room')
        self.assertEqual('waiting_input',response.status)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)

    def test_goal_revision_change_invalidates_pending_confirmation(self):
        code=self.code(self.phone('暂停'+self.title))
        self.goals.set_field(self.user,self.gid,'success_criteria','新的用户验收标准')
        response=self.phone('确认操作 '+code)
        self.assertEqual('waiting_input',response.status);self.assertIn('变化',response.text)

    def test_stale_focus_cannot_silently_target_a_new_goal_revision(self):
        self.phone('目标详情 '+self.gid)
        self.goals.set_field(self.user,self.gid,'success_criteria','更新后的验收标准')
        response=self.phone('暂停这个目标')
        self.assertEqual('waiting_input',response.status);self.assertIn('变化',response.text)
        self.assertNotIn('确认操作',response.text)

    def test_expired_confirmation_does_not_modify_goal(self):
        code=self.code(self.phone('暂停'+self.title))
        self.db.execute('UPDATE natural_control_approvals SET expires_at=?',((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),))
        response=self.phone('确认操作 '+code)
        self.assertEqual('waiting_input',response.status);self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)

    def test_new_focus_invalidates_unconfirmed_action_for_other_goal(self):
        second=self.goals.create(self.user,'另一个待跟进目标')
        code=self.code(self.phone('暂停'+self.title))
        self.phone('目标详情 '+second.goal_id[:8])
        response=self.phone('确认操作 '+code)
        self.assertEqual('waiting_input',response.status)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)

    def test_negative_and_compound_requests_do_not_generate_write_approval(self):
        self.phone('目标详情 '+self.gid)
        for text in ('先不要暂停这个目标','先暂停再恢复这个目标','我应该暂停这个目标吗'):
            with self.subTest(text=text):
                reply=self.phone(text);self.assertEqual('waiting_input',reply.status)
                self.assertNotIn('确认操作',reply.text)

    def test_natural_field_edit_copies_user_value_and_requires_confirmation(self):
        self.phone('目标详情 '+self.gid)
        proposal=self.phone('把这个目标的完成标准改为：本人审阅两份研究结论')
        self.code(proposal);self.assertIn('本人审阅两份研究结论',proposal.text)
        self.assertNotEqual('本人审阅两份研究结论',self.goals.get(self.user,self.gid).success_criteria)
        self.phone('确认')
        self.assertEqual('本人审阅两份研究结论',self.goals.get(self.user,self.gid).success_criteria)

    def test_two_step_natural_termination_retains_existing_final_gate(self):
        self.phone('目标详情 '+self.gid)
        self.code(self.phone('终止这个目标'))
        next_preview=self.phone('确认');self.code(next_preview)
        self.assertNotEqual('terminated',self.goals.get(self.user,self.gid).status)
        done=self.phone('确认')
        self.assertEqual('completed',done.status);self.assertEqual('terminated',self.goals.get(self.user,self.gid).status)

    def test_duplicate_confirmation_reuses_receipt_not_effect(self):
        self.code(self.phone('暂停'+self.title))
        first=self.phone('确认',mid='same-confirm');revision=self.goals.get(self.user,self.gid).revision
        again=self.phone('确认',mid='same-confirm')
        self.assertEqual(first.text,again.text);self.assertEqual(revision,self.goals.get(self.user,self.gid).revision)

    def test_other_user_goal_and_project_private_goal_are_not_selected(self):
        other=self.goals.create('another-user','其他用户的私密目标')
        project=ScopeStore(self.db).create(self.user,'隔离项目')
        private=GoalStore(self.db,project.project_id).create(self.user,'项目私有研究目标')
        for text in ('看看目标'+other.goal_id[:8]+'的情况','暂停'+private.title):
            response=self.phone(text);self.assertEqual('waiting_input',response.status)
            self.assertNotIn('确认操作',response.text)
        self.assertNotIn(private.title,self.phone('我的目标状态').text)

    def test_project_switch_invalidates_goal_confirmation(self):
        code=self.code(self.phone('暂停'+self.title))
        project=ScopeStore(self.db).create(self.user,'其他项目')
        ScopeStore(self.db).select(self.user,project.project_id)
        response=self.phone('确认操作 '+code)
        self.assertEqual('waiting_input',response.status)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)

    def test_mobile_modify_then_cli_read_then_cli_modify_then_mobile_read(self):
        self.code(self.phone('暂停'+self.title));self.phone('确认')
        self.assertIn('已暂停',self.cli('看看'+self.title+'的进展').text)
        code=self.code(self.cli('恢复'+self.title));self.cli_confirm(code)
        self.assertIn('已确认',self.phone('看看'+self.title+'的状态').text)

    def test_expired_focus_requires_named_target_again(self):
        self.phone('目标详情 '+self.gid)
        self.db.execute('UPDATE goal_dialogue_focus SET expires_at=?',((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),))
        response=self.phone('暂停这个目标')
        self.assertEqual('waiting_input',response.status);self.assertNotIn('确认操作',response.text)

    def test_goal_title_is_data_not_pause_resume_or_termination_intent(self):
        name='暂停旧方案和恢复新方案的研究'
        goal=self.goals.create(self.user,name)
        response=self.phone('查看'+name+'的状态')
        self.assertEqual('completed',response.status);self.assertIn(goal.goal_id[:8],response.text)
        self.assertNotIn('确认操作',response.text)

    def test_field_value_containing_old_title_is_preserved_exactly(self):
        self.phone('目标详情 '+self.gid)
        value=self.title+'（已调整）'
        preview=self.phone('把这个目标的名称改为：'+value)
        self.code(preview);self.phone('确认')
        self.assertEqual(value,self.goals.get(self.user,self.gid).title)

    def test_natural_completion_does_not_bypass_r2_or_create_another_goal(self):
        self.phone('目标详情 '+self.gid)
        response=self.phone('把这个目标完成')
        self.assertEqual('waiting_input',response.status);self.assertNotIn('确认操作',response.text)
        self.assertFalse(self.goals.is_completed(self.f.fixture.goal.goal_id))
        self.assertEqual(1,len(self.goals.list(self.user)))

    def test_encrypted_wecom_natural_pause_and_cli_review_same_goal(self):
        from runtime.conversation.wecom_dev import create_app
        from tests.runtime.test_wecom_adapter import WeComTests
        fixture=WeComTests();fixture.setUp();self.addCleanup(fixture.tearDown)
        fixture.config=replace(fixture.config,sender_users={'alice':self.user})
        with patch('runtime.conversation.wecom_dev.WeComConfig.from_environment',return_value=fixture.config),patch(
                'runtime.conversation.wecom_dev.model_client',side_effect=AssertionError('no external model')):
            app,service=create_app(self.f.fixture.path,None,control_only=True)
        service.adapter.outbound=fixture.outbound
        self.addCleanup(lambda:service._gateway_local.gateway.agent.harness.store.db.close())
        for text in ('暂停'+self.title,'确认'):
            query,body=fixture.callback(msg_id=uuid4().hex,text=text)
            self.assertEqual('200 OK',fixture.call_app(app,'POST',query,body)[0]);self.assertTrue(service.process_one())
        self.assertIn('已暂停',fixture.outbound.calls[-1][1])
        self.assertIn('已暂停',self.cli('看看'+self.title+'的状态').text)

    def test_active_continue_then_short_next_step_query_keeps_target(self):
        response=self.phone('继续推进'+self.title)
        self.assertEqual('waiting_input',response.status)
        next_step=self.phone('查看下一步')
        self.assertEqual('completed',next_step.status);self.assertIn(self.gid,next_step.text)

    def test_edited_goal_can_be_confirmed_naturally_without_review_reauthorization(self):
        self.phone('目标详情 '+self.gid)
        self.code(self.phone('把这个目标的完成标准改为：本人核对研究结果'));self.phone('确认')
        preview=self.phone('确认这个目标');self.code(preview)
        self.assertFalse(self.goals.get(self.user,self.gid).confirmed_at)
        self.assertEqual('completed',self.phone('确认').status)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)
        self.assertEqual('revoked',self.f.fixture.reviews.authorization(self.user,self.gid)['status'])

    def test_created_draft_is_the_focus_for_followup_fields(self):
        create=self.phone('未来两周持续整理机器学习笔记')
        self.code(create);self.assertEqual('completed',self.phone('确认').status)
        draft=[g for g in self.goals.list(self.user) if g.goal_id[:8]!=self.gid][0]
        follow=self.phone('把这个目标的完成标准改为：本人审阅一份笔记')
        self.code(follow);self.assertIn(draft.goal_id[:8],follow.text)
        self.phone('确认')
        self.assertEqual('本人审阅一份笔记',self.goals.get(self.user,draft.goal_id[:8]).success_criteria)

    def test_goal_list_can_be_requested_without_a_fixed_command(self):
        self.goals.create(self.user,'第二个长期研究目标')
        response=self.cli('我有哪些目标？')
        self.assertEqual('completed',response.status);self.assertIn(self.gid,response.text)
        self.assertIn('第二个长期研究目标',response.text)

    def test_project_goal_roundtrip_is_scoped_and_focus_cannot_leak_back(self):
        scopes=ScopeStore(self.db);project=scopes.create(self.user,'研究项目')
        scopes.select(self.user,project.project_id)
        store=GoalStore(self.db,project.project_id);goal=store.create(self.user,'项目级研究验收')
        for key,value in (('success_criteria','项目独立标准'),('deadline_note','无期限'),('review_rhythm','手动')):
            store.set_field(self.user,goal.goal_id[:8],key,value)
        store.confirm(self.user,goal.goal_id[:8])
        detail=self.phone('看看项目级研究验收的状态')
        self.assertEqual('completed',detail.status);self.assertIn(goal.goal_id[:8],detail.text)
        self.code(self.phone('暂停这个目标'));self.phone('确认')
        self.assertIn('已暂停',self.cli('查看项目级研究验收的进度').text)
        self.assertEqual('confirmed',self.goals.get(self.user,self.gid).status)
        scopes.select(self.user,None)
        self.assertNotIn('确认操作',self.phone('恢复这个目标').text)

    def test_0052_is_additive_and_reentry_preserves_history(self):
        from runtime.database import connection
        from tests.runtime.test_goal_review_workflow import GoalReviewWorkflowTests
        f=GoalReviewWorkflowTests();prior=[p for p in connection._files() if p.name<'0052_']
        with patch.object(connection,'_files',return_value=prior):f.setUp()
        self.addCleanup(f.tearDown)
        before=tuple(f.db.execute('SELECT * FROM personal_goals').fetchone())
        connection.init_db(f.db);connection.init_db(f.db)
        self.assertEqual(before,tuple(f.db.execute('SELECT * FROM personal_goals').fetchone()))
        self.assertEqual(0,f.db.execute('SELECT count(*) FROM goal_dialogue_focus').fetchone()[0])

    def test_0052_failure_rolls_back_without_modifying_old_goal(self):
        from runtime.database import connection
        from tests.runtime.test_goal_review_workflow import GoalReviewWorkflowTests
        from pathlib import Path
        import sqlite3
        f=GoalReviewWorkflowTests();prior=[p for p in connection._files() if p.name<'0052_']
        with patch.object(connection,'_files',return_value=prior):f.setUp()
        self.addCleanup(f.tearDown)
        before=tuple(f.db.execute('SELECT * FROM personal_goals').fetchone())
        original=next(p for p in connection._files() if p.name.startswith('0052_'))
        broken=Path(f.temp.name)/original.name
        broken.write_text(original.read_text()+'\nINSERT INTO missing_table VALUES (1);',encoding='utf-8')
        with patch.object(connection,'_files',return_value=[*prior,broken]):
            with self.assertRaises(sqlite3.OperationalError):connection.init_db(f.db)
        self.assertFalse(f.db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_dialogue_focus'").fetchone())
        self.assertEqual(before,tuple(f.db.execute('SELECT * FROM personal_goals').fetchone()))

    def test_goal_and_task_resume_are_not_silently_conflated(self):
        self.goals.pause(self.user,self.gid);self.phone('目标详情 '+self.gid)
        result=self.phone('恢复这个目标的任务')
        self.assertEqual('waiting_input',result.status);self.assertNotIn('确认操作',result.text)
        self.assertEqual('paused',self.goals.get(self.user,self.gid).status)

    def test_two_field_changes_require_separate_clarification(self):
        self.phone('目标详情 '+self.gid)
        result=self.phone('把这个目标的期限改为：无期限；完成标准改为：新标准')
        self.assertEqual('waiting_input',result.status);self.assertNotIn('确认操作',result.text)
