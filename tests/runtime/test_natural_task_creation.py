"""Natural requirements create a Task only; isolated SQLite and encrypted Mock WeCom."""
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from runtime.cli.__main__ import execute
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from tests.runtime import test_pending_control_idempotency as fixtures


class NaturalTaskCreationTests(unittest.TestCase):
    request = '帮我修复 README 链接；范围：只修改 README.md；验收：源码链接正确'

    def setUp(self):
        self.f = fixtures.PendingControlIdempotencyTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.reopen_service(humanize=True)
        self.db, self.scope = self.f.db, self.f.scope
        self.scope.select('user', self.f.a.project_id)
        self.goals = GoalStore(self.db, self.f.a.project_id)
        self.goal = self.make_goal(self.goals, '完善项目文档')
        self.tasks = GoalTaskStore(self.db, self.goals)
        launcher = patch('runtime.router.codex_cli.subprocess.Popen',
                         side_effect=AssertionError('Codex must never start'))
        self.launch = launcher.start()
        self.addCleanup(launcher.stop)

    def make_goal(self, goals, title):
        goal = goals.create('user', title)
        for key, value in [('success_criteria', '资料清楚可核对'), ('deadline_note', '无期限'),
                           ('review_rhythm', '手动复查'), ('completion_mode', 'direct')]:
            self.assertTrue(goals.set_field('user', goal.goal_id[:8], key, value))
        self.assertIsNone(goals.confirm('user', goal.goal_id[:8])[1])
        return goals.get('user', goal.goal_id[:8])

    def phone(self, text, sender='alice', mid=None):
        self.f.callback(text, sender=sender, mid=mid)
        return self.f.outbound.calls[-1][1]

    def cli(self, text, sender='cli-owner'):
        return execute(self.db, 'user', sender, text, None, None, presentation=True)[0]

    def count(self):
        return self.db.execute('SELECT count(*) FROM personal_goal_tasks').fetchone()[0]

    def private(self, text):
        self.assertNotRegex(text, r'\b[0-9a-f]{8}(?:-[0-9a-f-]{27})?\b')
        for value in ['确认码', 'Task ID', 'Execution ID', 'waiting_input', '--expect-', '"project_id"']:
            self.assertNotIn(value, text)

    def preview(self, text=None):
        result = self.phone(text or self.request)
        self.assertIn('确认', result)
        self.assertIn('取消', result)
        self.assertIn('只创建', result)
        self.assertEqual(0, self.count())
        self.assertEqual('pending', self.f.approval()['status'])
        self.private(result)
        return result

    def test_complete_requirement_previews_without_creation(self):
        text = self.preview()
        self.assertIn(self.goal.title, text)
        self.assertIn('README.md', text)
        self.assertIn('源码链接正确', text)

    def test_confirm_creates_one_planned_task_no_execution_or_budget(self):
        self.preview()
        text = self.phone('确认')
        self.assertIn('已创建', text)
        self.private(text)
        task = self.tasks.list_for_goal('user', self.goal.goal_id[:8])[0]
        self.assertEqual('planned', task.status)
        self.assertIn('只修改 README.md', task.success_criteria)
        self.assertIn('源码链接正确', task.success_criteria)
        for table in ['agent_handoffs', 'codex_executions', 'project_task_executions',
                      'project_task_model_budgets', 'goal_evidence']:
            self.assertEqual(0, self.db.execute('SELECT count(*) FROM '+table).fetchone()[0])
        self.launch.assert_not_called()
        self.assertEqual('confirmed', self.goals.get('user', self.goal.goal_id[:8]).status)

    def test_cancel_does_not_create(self):
        self.preview()
        self.assertIn('取消', self.phone('取消'))
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_missing_scope_then_acceptance_continuous_clarification(self):
        text = self.phone('帮我修复 README 链接')
        self.assertIn('范围', text)
        self.assertIsNone(self.f.approval())
        self.assertIn('验收', self.phone('只修改 README.md，不修改其他文件'))
        text = self.phone('源码链接正确，离线测试通过')
        self.assertIn('确认', text)
        self.private(text)
        self.phone('确认')
        self.assertEqual(1, self.count())

    def test_cancel_during_clarification_clears_draft(self):
        self.phone('帮我修复 README 链接')
        self.assertIn('取消', self.phone('取消'))
        self.phone('只修改 README.md')
        self.phone('源码链接正确')
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_multiple_goals_asks_for_name_then_reuses_requirement(self):
        self.make_goal(self.goals, '提升页面体验')
        text = self.phone(self.request)
        self.assertIn('哪个目标', text)
        self.private(text)
        self.assertIsNone(self.f.approval())
        text = self.phone('完善项目文档')
        self.assertIn('确认', text)
        self.phone('确认')
        self.assertEqual(1, len(self.tasks.list_for_goal('user', self.goal.goal_id[:8])))

    def test_no_confirmed_goal_never_creates_goal_implicitly(self):
        self.scope.select('user', self.f.b.project_id)
        text = self.phone(self.request)
        self.assertIn('目标', text)
        self.assertIn('确认', text)
        self.assertEqual(1, self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0])
        self.assertIsNone(self.f.approval())

    def test_goal_name_in_request_resolves_ambiguity(self):
        self.make_goal(self.goals, '提升页面体验')
        self.preview(self.request+'；目标：完善项目文档')
        self.phone('确认')
        self.assertEqual(1, len(self.tasks.list_for_goal('user', self.goal.goal_id[:8])))

    def test_same_message_id_deduplicates_preview_and_confirmation(self):
        self.phone(self.request, mid='req-one')
        row = self.f.approval()
        sent = len(self.f.outbound.calls)
        self.f.callback(self.request, mid='req-one')
        self.assertEqual(sent, len(self.f.outbound.calls))
        self.assertEqual(row, self.f.approval())
        self.phone('确认', mid='confirm-one')
        self.f.callback('确认', mid='confirm-one')
        self.assertEqual(1, self.count())

    def test_distinct_repeat_preserves_pending_code_and_expiry(self):
        self.preview()
        before = self.f.approval()
        self.assertIn('已有待确认', self.phone(self.request))
        self.assertEqual(before, self.f.approval())
        self.phone('确认')
        self.phone('确认')
        self.assertEqual(1, self.count())

    def test_same_requirement_after_creation_does_not_create_duplicate(self):
        self.preview()
        self.phone('确认')
        self.assertIn('已存在', self.phone(self.request))
        self.phone('确认')
        self.assertEqual(1, self.count())

    def test_cli_uses_same_preview_and_confirmation(self):
        result = self.cli(self.request)
        self.assertEqual('waiting_input', result.status)
        self.assertIn('只创建', result.text)
        self.private(result.text)
        result = self.cli('确认')
        self.assertIn('已创建', result.text)
        self.private(result.text)
        self.assertEqual(1, self.count())

    def test_cli_new_gateway_each_turn_restores_clarification(self):
        self.assertIn('范围', self.cli('帮我修复 README 链接').text)
        self.assertIn('验收', self.cli('只修改 README.md').text)
        self.assertIn('确认', self.cli('链接正确').text)
        self.cli('确认')
        self.assertEqual(1, self.count())

    def test_cross_channel_cannot_consume_phone_preview(self):
        self.preview()
        self.cli('确认')
        self.assertEqual(0, self.count())
        self.assertEqual('pending', self.f.approval()['status'])

    def test_cross_session_cannot_consume_preview(self):
        self.preview()
        self.phone('确认', sender='bob')
        self.assertEqual(0, self.count())
        self.phone('确认')
        self.assertEqual(1, self.count())

    def test_cross_user_cannot_consume_preview(self):
        self.preview()
        self.phone('确认', sender='charlie')
        self.assertEqual(0, self.count())

    def test_expired_approval_rejects_confirmation(self):
        self.preview()
        self.db.execute("UPDATE natural_control_approvals SET expires_at=?", ((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),))
        self.assertIn('过期', self.phone('确认'))
        self.assertEqual(0, self.count())

    def test_state_change_rejects_old_confirmation(self):
        self.preview()
        self.goals.set_field('user', self.goal.goal_id[:8], 'success_criteria', '新的标准')
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_mode_change_cannot_reuse_draft_or_approval(self):
        self.phone('帮我修复 README 链接')
        self.scope.select('user', self.f.b.project_id)
        self.phone('只修改 README.md')
        self.phone('源码链接正确')
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_personal_task_is_not_attached_to_project_goal(self):
        personal = GoalStore(self.db)
        goal = self.make_goal(personal, '维护个人资料')
        self.scope.select('user', None)
        self.preview()
        self.phone('确认')
        self.assertEqual(1, len(GoalTaskStore(self.db, personal).list_for_goal('user', goal.goal_id[:8])))
        self.assertEqual(0, len(self.tasks.list_for_goal('user', self.goal.goal_id[:8])))

    def test_named_other_project_requires_switch_does_not_change_mode(self):
        text = self.phone('在 Synthetic B 项目创建任务：修复 README 链接；范围：README.md；验收：链接正确')
        self.assertIn('切换', text)
        self.assertEqual(self.f.a.project_id, self.scope.current('user').project_id)
        self.assertEqual(0, self.count())

    def test_project_goal_cannot_be_referenced_from_personal(self):
        self.scope.select('user', None)
        self.phone(self.request+'；目标：完善项目文档')
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_discussion_never_creates_pending_task(self):
        for text in ['我想讨论 Codex 和 Claude Code 如何协作开发项目',
                     '现在项目功能越来越多，接下来应该怎么安排任务？',
                     '如何创建任务并让 Codex 执行？']:
            self.phone(text)
            self.assertIsNone(self.f.approval())
            self.assertEqual(0, self.count())
        self.launch.assert_not_called()

    def test_uncertain_answer_does_not_invent_acceptance(self):
        self.phone('帮我修复 README 链接')
        self.phone('只修改 README.md')
        self.phone('随便，你决定吧')
        self.assertIsNone(self.f.approval())
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_changed_criteria_invalidates_old_preview(self):
        self.preview()
        before = self.f.approval()
        self.phone('验收改为：链接正确且离线测试通过')
        after = self.f.approval()
        self.assertNotEqual(before['approval_code'], after['approval_code'])
        self.phone('确认操作 '+before['approval_code'])
        self.assertEqual(0, self.count())
        self.phone('确认')
        self.assertIn('离线测试通过', self.db.execute('SELECT success_criteria FROM personal_goal_tasks').fetchone()[0])

    def test_sensitive_input_is_not_saved_in_draft(self):
        self.phone('帮我修复 README 链接')
        secret='sk-'+'x'*40
        self.phone('范围：README.md；验收：使用 API_KEY='+secret)
        self.assertIsNone(self.f.approval())
        for row in self.db.execute('SELECT response_json FROM conversation_messages'):
            self.assertNotIn(secret, row[0] or '')

    def test_sending_preview_is_not_replayed(self):
        self.f.outbound.failure = 'crash'
        with self.assertRaises(SystemExit):
            self.f.callback(self.request, mid='sending-task')
        before = self.f.approval()
        self.assertIsNotNone(before)
        self.assertEqual('sending', self.f.delivery('sending-task')['status'])
        self.phone(self.request)
        self.assertEqual(before, self.f.approval())
        self.assertEqual('sending', self.f.delivery('sending-task')['status'])

    def test_unknown_preview_is_not_replayed(self):
        self.f.outbound.failure = 'unknown'
        with self.assertLogs('runtime.conversation.wecom_callback', level='ERROR'):
            self.f.callback(self.request, mid='unknown-task')
        before = self.f.approval()
        self.assertIsNotNone(before)
        self.phone(self.request)
        self.assertEqual(before, self.f.approval())
        self.assertEqual('unknown', self.f.delivery('unknown-task')['status'])

    def test_new_clarification_supersedes_unrelated_pending_switch(self):
        self.phone('切到Synthetic B项目')
        self.assertEqual('pending', self.f.approval()['status'])
        self.phone('帮我修复 README 链接')
        self.phone('确认')
        self.assertEqual(self.f.a.project_id, self.scope.current('user').project_id)
        self.assertEqual(0, self.count())

    def test_invalid_criteria_edit_cannot_confirm_old_task(self):
        self.preview()
        self.phone('验收改为：随便，你决定吧')
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_plain_acknowledgement_is_not_an_acceptance_standard(self):
        self.phone('帮我修复 README 链接')
        self.phone('只修改 README.md')
        self.phone('好的')
        self.assertIsNone(self.f.approval())

    def test_current_goal_focus_disambiguates_by_session(self):
        self.make_goal(self.goals, '提升页面体验')
        self.phone('目标详情 '+self.goal.goal_id[:8])
        self.preview()
        self.phone('确认')
        self.assertEqual(1, len(self.tasks.list_for_goal('user', self.goal.goal_id[:8])))

    def test_focus_from_another_session_is_not_reused(self):
        self.make_goal(self.goals, '提升页面体验')
        self.phone('目标详情 '+self.goal.goal_id[:8], sender='bob')
        text = self.phone(self.request)
        self.assertIn('哪个目标', text)
        self.assertIsNone(self.f.approval())

    def test_two_sessions_pending_same_task_cannot_create_twice(self):
        self.preview()
        self.phone(self.request, sender='bob')
        self.assertEqual('pending', self.f.approval('bob')['status'])
        self.phone('确认')
        self.phone('确认', sender='bob')
        self.assertEqual(1, self.count())

    def test_goal_names_do_not_leak_from_other_project(self):
        self.scope.select('user', self.f.b.project_id)
        goals = GoalStore(self.db, self.f.b.project_id)
        self.make_goal(goals, '另一个项目的私人目标')
        self.scope.select('user', self.f.a.project_id)
        text = self.phone(self.request)
        self.assertNotIn('另一个项目的私人目标', text)
        self.phone('确认')
        self.assertEqual(1, len(self.tasks.list_for_goal('user', self.goal.goal_id[:8])))

    def test_task_draft_cannot_be_resumed_from_other_session(self):
        self.phone('帮我修复 README 链接')
        self.phone('只修改 README.md', sender='bob')
        self.phone('链接正确', sender='bob')
        self.phone('确认', sender='bob')
        self.assertEqual(0, self.count())
        self.assertIsNone(self.f.approval('bob'))

    def test_requesting_codex_work_only_drafts_task(self):
        self.preview('请让 Codex 修复 README 链接；范围：README.md；验收：链接正确')
        self.phone('确认')
        self.assertEqual(1, self.count())
        self.launch.assert_not_called()

    def test_requirement_can_use_natural_acceptance_phrase(self):
        self.preview('帮我修复 README 链接，只修改 README.md，完成后源码链接应指向正确文件')
        self.phone('确认')
        self.assertEqual(1, self.count())

    def test_missing_title_followup_keeps_other_fields(self):
        self.assertIn('目标', self.phone('创建一个任务；范围：README.md；验收：链接正确'))
        self.assertIn('确认', self.phone('修复 README 链接'))
        self.phone('确认')
        self.assertEqual(1, self.count())

    def test_scope_answer_can_start_with_development_verb(self):
        self.phone('帮我修复 README 链接')
        self.assertIn('验收', self.phone('修改 README.md'))
        self.assertIn('确认', self.phone('源码链接正确'))

    def test_withdrawn_criteria_are_not_restored_by_later_scope_edit(self):
        self.preview()
        self.phone('验收改为：还没想好')
        self.assertIn('验收', self.phone('范围改为：只修改 README.md'))
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_draft_expiration_blocks_continuation(self):
        self.phone('帮我修复 README 链接')
        with patch('runtime.conversation.task_dialogue._now',
                   return_value=datetime.now(timezone.utc)+timedelta(minutes=11)):
            self.assertIn('过期', self.phone('只修改 README.md'))
        self.phone('链接正确')
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_project_roundtrip_does_not_restore_old_clarification(self):
        self.phone('帮我修复 README 链接')
        self.scope.select('user', self.f.b.project_id)
        self.scope.select('user', self.f.a.project_id)
        self.assertIn('变化', self.phone('只修改 README.md'))
        self.phone('链接正确')
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_fixed_dependency_command_keeps_original_route(self):
        first = self.tasks.create('user', self.goal.goal_id[:8], '先检查', '检查通过')
        second = self.tasks.create('user', self.goal.goal_id[:8], '再调整', '调整通过')
        self.phone(f'添加任务依赖 {second.task_id[:8]} {first.task_id[:8]}')
        self.assertNotIn('任务草稿', self.f.outbound.calls[-1][1])
        self.assertEqual(2, self.count())

    def test_paused_goal_is_not_a_task_creation_target(self):
        self.goals.pause('user', self.goal.goal_id[:8])
        self.phone(self.request)
        self.phone('确认')
        self.assertEqual(0, self.count())

    def test_equivalent_request_prefix_reuses_same_pending_operation(self):
        self.preview()
        before = self.f.approval()
        self.phone('请'+self.request)
        self.assertEqual(before, self.f.approval())
        self.phone('确认')
        self.assertEqual(1, self.count())
