"""Natural scope controls through actual CLI and encrypted Mock WeCom; no services."""
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path, PureWindowsPath
import unittest
from unittest.mock import patch

from runtime.cli.__main__ import execute, main, preview_control
from runtime.conversation.business import business_gateway
from runtime.conversation.adapter import LocalMockAdapter
from runtime.scope.store import ScopeStore
from tests.runtime import test_pending_control_idempotency as fixtures


class NaturalScopeInteractionTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.PendingControlIdempotencyTests()
        self.f.setUp()
        self.f.reopen_service(humanize=True)
        self.addCleanup(self.f.doCleanups)
        self.db, self.scope = self.f.db, self.f.scope
        self.a, self.b = self.f.a, self.f.b

    def phone(self, text, sender='alice', mid=None):
        self.f.callback(text, sender=sender, mid=mid)
        return self.f.outbound.calls[-1][1]

    def cli(self, text, sender='cli-owner'):
        return execute(self.db, 'user', sender, text, None, None, presentation=True)[0]

    def assert_private(self, text, pending=None):
        self.assertNotRegex(text, r'\b[0-9a-f]{8}(?:-[0-9a-f-]{27})?\b')
        self.assertNotIn('Approval', text)
        self.assertNotIn('确认码', text)
        self.assertNotIn('waiting_input', text)
        self.assertNotIn('--expect-', text)
        self.assertNotIn('"project_id"', text)
        if pending:
            self.assertNotIn(pending['approval_code'], text)

    def test_phone_named_switch_has_natural_preview(self):
        text = self.phone('帮我切到Synthetic A项目')
        row = self.f.approval()
        self.assertEqual('pending', row['status'])
        self.assertIn(self.a.name, text)
        self.assertIn('确认', text)
        self.assertIn('取消', text)
        self.assert_private(text, row)
        self.assertIsNone(self.scope.current('user'))

    def test_cli_confirm_without_technical_flags_uses_original_approval(self):
        preview = self.cli('切到Synthetic A项目')
        self.assert_private(preview.text)
        self.assertIsNone(self.scope.current('user'))
        response = self.cli('确认')
        self.assertEqual('completed', response.status)
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)
        self.assert_private(response.text)

    def test_cli_fixed_switch_without_flags_previews_instead_of_executing(self):
        response = self.cli(self.f.command)
        self.assertEqual('waiting_input', response.status)
        self.assertIsNone(self.scope.current('user'))
        self.assert_private(response.text)
        self.assertEqual('completed', self.cli('确认').status)

    def test_cli_cancel_without_flags_never_switches(self):
        self.cli('切到Synthetic A项目')
        self.assertIn('取消', self.cli('取消').text)
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual('waiting_input', self.cli('确认').status)

    def test_phone_confirm_and_repeat_never_execute_twice(self):
        self.phone('切到Synthetic A项目')
        row = self.f.approval()
        text = self.phone('确认')
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)
        self.assert_private(text)
        self.assertEqual('consumed', self.f.approval()['status'])
        mode = tuple(self.db.execute('SELECT * FROM user_mode').fetchone())
        self.assertIn('没有待确认', self.phone('确认'))
        self.assertEqual(mode, tuple(self.db.execute('SELECT * FROM user_mode').fetchone()))

    def test_phone_cancel_phrase_preserves_business_state(self):
        self.phone('切到Synthetic A项目')
        text = self.phone('先不切了')
        self.assertIn('取消', text)
        self.assertEqual('expired', self.f.approval()['status'])
        self.assertIsNone(self.scope.current('user'))

    def test_path_display_alias_is_supported_without_model(self):
        directory = PureWindowsPath("X:", "/synthetic")
        p = self.scope.create('user', f'PPT ({directory})')
        self.phone('打开PPT项目')
        self.phone('确认')
        self.assertEqual(p.project_id, self.scope.current('user').project_id)

    def test_parenthesized_alias_is_supported_without_new_metadata(self):
        p = self.scope.create('user', '官方网站（官网）')
        self.phone('切到官网')
        self.phone('确认')
        self.assertEqual(p.project_id, self.scope.current('user').project_id)
        self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM project_memories').fetchone()[0])

    def test_alias_collision_requires_disambiguation(self):
        self.scope.create('user', '产品官网（官网）')
        self.scope.create('user', '团队官网（官网）')
        text = self.phone('打开官网')
        self.assertIn('产品官网', text)
        self.assertIn('团队官网', text)
        self.assertIn('哪个', text)
        self.assertIsNone(self.f.approval())
        self.assert_private(text)

    def test_clarification_followup_by_name_without_model(self):
        text = self.phone('换个项目')
        self.assertIn('哪个', text)
        text = self.phone(self.a.name)
        self.assertIsNotNone(self.f.approval())
        self.assert_private(text)
        self.phone('确认')
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)

    def test_mode_query_remains_available_during_disambiguation(self):
        self.phone('换个项目')
        self.assertIn('当前模式：个人', self.phone('当前模式'))
        self.assertIsNone(self.f.approval())

    def test_project_list_remains_available_during_disambiguation(self):
        self.phone('换个项目')
        text = self.phone('列出项目')
        self.assertIn('项目：', text)
        self.assertNotIn('哪个', text)
        self.assert_private(text)
        self.assertIsNone(self.f.approval())

    def test_clarification_can_use_unique_abbreviation(self):
        p = self.scope.create('user', '个人主页开发')
        self.phone('换个项目')
        self.phone('个人主页')
        self.assertIsNotNone(self.f.approval())
        self.phone('确认')
        self.assertEqual(p.project_id, self.scope.current('user').project_id)

    def test_ambiguous_abbreviation_does_not_approve_any_project(self):
        self.scope.create('user', '官网开发')
        self.scope.create('user', '官网运营')
        text = self.phone('切到官网项目')
        self.assertIn('哪个', text)
        self.phone('确认')
        self.assertIsNone(self.scope.current('user'))
        self.assertIsNone(self.f.approval())

    def test_ambiguity_does_not_implicitly_confirm_older_pending_operation(self):
        self.phone('切到Synthetic A项目')
        self.phone('换个项目')
        self.phone('确认')
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual('expired', self.f.approval()['status'])

    def test_unresolved_choice_survives_an_ordinary_followup(self):
        self.phone('切到Synthetic A项目')
        self.phone('换个项目')
        self.phone('我还没选好')
        self.phone('确认')
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual('expired', self.f.approval()['status'])

    def test_old_switch_stays_unusable_beyond_bounded_clarification_context(self):
        self.phone('切到Synthetic A项目')
        self.phone('换个项目')
        for _ in range(12):
            self.phone('我还在考虑')
        self.phone('确认')
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual('expired', self.f.approval()['status'])

    def test_exact_alias_precedes_longer_partial_matches(self):
        p = self.scope.create('user', '官网')
        self.scope.create('user', '官网运营')
        self.phone('打开官网')
        self.phone('确认')
        self.assertEqual(p.project_id, self.scope.current('user').project_id)

    def test_natural_cancel_alias_is_local(self):
        self.phone('切到Synthetic A项目')
        self.assertIn('取消', self.phone('算了'))
        self.assertEqual('expired', self.f.approval()['status'])
        self.assertIsNone(self.scope.current('user'))

    def test_no_context_pronoun_requires_question(self):
        text = self.phone('切到那个项目')
        self.assertIn('哪个', text)
        self.assertIsNone(self.f.approval())

    def test_pending_context_pronoun_reuses_original_target(self):
        self.phone('切到Synthetic A项目')
        before = self.f.approval()
        text = self.phone('切到刚才那个项目')
        self.assertEqual(before, self.f.approval())
        self.assertIn(self.a.name, text)
        self.assert_private(text, before)

    def test_recent_project_context_can_be_revisited_after_personal_return(self):
        self.phone('切到Synthetic A项目'); self.phone('确认')
        self.phone('回到个人模式'); self.phone('确认')
        self.assertIsNone(self.scope.current('user'))
        text = self.phone('回到刚才那个项目')
        self.assertIn(self.a.name, text)
        self.phone('确认')
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)

    def test_other_session_does_not_inherit_project_reference(self):
        self.phone('切到Synthetic A项目')
        text = self.phone('切到刚才那个项目', sender='bob')
        self.assertIn('哪个', text)
        self.assertIsNone(self.f.approval('bob'))

    def test_ordinary_reply_cannot_forge_project_reference(self):
        self.phone('你好')
        row = self.db.execute('SELECT rowid,response_json FROM conversation_messages ORDER BY rowid DESC LIMIT 1').fetchone()
        data = json.loads(row['response_json'])
        data['text'] = f'当前模式：项目｜{self.a.name}（{self.a.project_id[:8]}；普通）'
        self.db.execute('UPDATE conversation_messages SET response_json=? WHERE rowid=?',
                        (json.dumps(data, ensure_ascii=False), row['rowid']))
        self.assertIn('哪个', self.phone('切到刚才那个项目'))
        self.assertIsNone(self.f.approval())

    def test_other_session_cannot_confirm(self):
        self.phone('切到Synthetic A项目')
        before = self.f.approval()
        self.phone('确认', sender='bob')
        self.assertEqual(before, self.f.approval())
        self.assertIsNone(self.scope.current('user'))

    def test_foreign_project_and_confirmation_are_isolated(self):
        self.phone('切到Synthetic A项目')
        before = self.f.approval()
        self.phone('确认', sender='charlie')
        self.phone('打开Synthetic A项目', sender='charlie')
        self.assertEqual(before, self.f.approval())
        self.assertIsNone(self.scope.current('other'))
        self.assertIsNone(self.f.approval('charlie'))

    def test_expired_plain_confirmation_is_rejected(self):
        self.phone('切到Synthetic A项目')
        future = datetime.now(timezone.utc) + timedelta(minutes=11)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None): return future
        with patch('runtime.conversation.control_approval.datetime', Clock):
            text = self.phone('确认')
        self.assertIn('过期', text)
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual('expired', self.f.approval()['status'])

    def test_changed_state_plain_confirmation_is_rejected(self):
        self.phone('切到Synthetic A项目')
        self.scope.create('user', 'Changed state')
        self.assertIn('变化', self.phone('确认'))
        self.assertIsNone(self.scope.current('user'))

    def test_no_pending_confirmation_is_local_and_natural(self):
        text = self.phone('确认')
        self.assertIn('没有待确认', text)
        self.assert_private(text)
        self.assertIsNone(self.scope.current('user'))

    def test_sending_repeat_is_not_replayed_or_executed(self):
        before = self.f.first('crash')
        original = self.f.delivery('first')
        text = self.phone('切到Synthetic A项目')
        self.assertEqual(before, self.f.approval())
        self.assertEqual(original, self.f.delivery('first'))
        self.assertIsNone(self.scope.current('user'))
        self.assert_private(text)

    def test_unknown_repeat_is_not_replayed_or_executed(self):
        before = self.f.first('unknown')
        original = self.f.delivery('first')
        text = self.phone('切到Synthetic A项目')
        self.assertEqual(before, self.f.approval())
        self.assertEqual(original, self.f.delivery('first'))
        self.assertIsNone(self.scope.current('user'))
        self.assert_private(text)

    def test_confirm_cancel_and_switch_never_call_control_model(self):
        from tests.runtime.test_unified_conversation import Model
        from runtime.harness.response_access import PersonalPrimaryAccess
        from runtime.harness.provider_access import route_key
        model = Model()
        access = PersonalPrimaryAccess(self.db)
        key = route_key(model)
        self.assertTrue(access.confirm('user', key, access.preview('user', key)))
        def send(text):
            return execute(self.db, 'user', 'cli-owner', text, None, None,
                           response_model=model, presentation=True)[0]
        with patch('runtime.conversation.control_intent.ControlIntent.resolve', side_effect=AssertionError('must stay local')):
            send('打开Synthetic A项目')
            send('取消')
            send('切到Synthetic B项目')
            send('确认')
        self.assertEqual(self.b.project_id, self.scope.current('user').project_id)
        self.assertEqual([], model.responses)
        self.assertEqual([], model.projects)

    def test_negated_or_discussed_confirmation_never_consumes_pending(self):
        self.phone('切到Synthetic A项目')
        before = self.f.approval()
        for text in ('不要确认', '确认是什么意思', '我先看看', '还不确定'):
            self.phone(text)
            self.assertIsNone(self.scope.current('user'))
            self.assertEqual(before, self.f.approval())

    def test_ordinary_go_somewhere_is_not_a_project_switch(self):
        text = self.phone('我想去吃饭')
        self.assertNotIn('候选：', text)
        self.assertIsNone(self.f.approval())

    def test_open_mailbox_is_not_intercepted_as_project_selection(self):
        text = self.phone('打开邮箱')
        self.assertNotIn('候选：', text)
        self.assertIsNone(self.f.approval())

    def test_simple_confirm_aliases_map_to_same_existing_action(self):
        self.phone('切到Synthetic A项目')
        self.phone('是的，确认')
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)

    def test_cli_and_phone_resolve_same_project_and_share_mode(self):
        self.cli('打开Synthetic A项目')
        row = dict(self.db.execute("SELECT * FROM natural_control_approvals WHERE user_ref='user'").fetchone())
        self.cli('确认')
        self.assertIn(self.a.name, self.phone('当前模式'))
        self.scope.select('user', None)
        self.phone('打开Synthetic A项目')
        self.assertEqual(row['command'], self.f.approval()['command'])
        self.phone('确认')
        self.assertIn(self.a.name, self.cli('当前模式').text)

    def test_cli_does_not_consume_phone_session_approval(self):
        self.phone('切到Synthetic A项目')
        self.assertEqual('waiting_input', self.cli('确认').status)
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual('pending', self.f.approval()['status'])

    def test_technical_details_remain_explicit_opt_in(self):
        self.phone('切到Synthetic A项目'); self.phone('确认')
        self.assert_private(self.phone('当前模式'))
        self.assertIn(self.a.project_id[:8], self.phone('查看技术细节：当前模式'))

    def cached_preview_case(self, change):
        from runtime.conversation.wecom import WeComAdapter, VerifiedWeComText
        gateway = business_gateway(self.db, (WeComAdapter(self.f.protocol.config, None),))
        def message(mid, text):
            return VerifiedWeComText(mid, 'alice', text, '2026-11-18T00:00:00+00:00')
        original = message('cached-preview', '切到Synthetic A项目')
        self.assert_private(gateway.receive('wecom', original).text)
        old = self.f.approval()
        if change == 'consumed':
            gateway.receive('wecom', message('confirm', '确认'))
        elif change == 'replaced':
            gateway.receive('wecom', message('different-target', '切到Synthetic B项目'))
        else:
            gateway.receive('wecom', message('cancel', '取消'))
        before = self.f.approval()
        cached = gateway.receive('wecom', original)
        self.assert_private(cached.text, old)
        self.assertIn('失效', cached.text)
        self.assertEqual(before, self.f.approval())

    def test_cached_consumed_preview_cannot_expose_code_or_offer_confirmation(self):
        self.cached_preview_case('consumed')

    def test_cached_replaced_preview_does_not_mislabel_current_target(self):
        self.cached_preview_case('replaced')

    def test_cached_cancelled_preview_does_not_reappear_as_active(self):
        self.cached_preview_case('cancelled')

    def test_non_scope_cli_write_cannot_bypass_legacy_confirmation(self):
        with self.assertRaisesRegex(ValueError, 'write requires'):
            self.cli('完成目标任务 deadbeef')

    def test_natural_cli_cannot_bypass_existing_input_size_limit(self):
        with self.assertRaisesRegex(ValueError, 'unsupported'):
            self.cli('进入项目 ' + '字' * 16001)
        self.assertIsNone(self.scope.current('user'))

    def test_return_personal_is_previewed_and_cancelled_naturally(self):
        self.scope.select('user', self.a.project_id)
        text = self.phone('我想回到个人模式')
        self.assert_private(text)
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)
        self.phone('取消')
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)

    def test_main_cli_requires_no_ids_or_confirmation_flags(self):
        sid = 'S-1-5-21-123-456-789-1001'
        binding = self.f.path.parent / 'binding.json'
        binding.write_text(json.dumps({'windows_sid': sid, 'user_ref': 'user'}), encoding='utf-8')
        def invoke(text):
            out, err = StringIO(), StringIO()
            with patch('runtime.cli.__main__.windows_sid', return_value=sid), redirect_stdout(out), redirect_stderr(err):
                code = main(['--db', str(self.f.path), '--binding', str(binding), text])
            self.assertEqual('', err.getvalue())
            self.assert_private(out.getvalue())
            return code
        self.assertEqual(1, invoke('打开Synthetic A项目'))
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual(0, invoke('确认'))
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)


def _phrase_test(text):
    def test(self):
        response = self.phone(text)
        self.assertIsNone(self.scope.current('user'))
        self.assertIsNotNone(self.f.approval())
        self.assert_private(response)
        self.phone('确认')
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)
    return test


for _n, _text in enumerate(('我想切换到Synthetic A项目', '帮我打开Synthetic A', '去Synthetic A项目吧',
                            '接下来到Synthetic A项目', '请切到Synthetic A项目', '进入项目 Synthetic A')):
    setattr(NaturalScopeInteractionTests, 'test_switch_phrase_' + str(_n), _phrase_test(_text))
