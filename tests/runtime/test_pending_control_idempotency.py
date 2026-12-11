"""Pending approval idempotency; isolated SQLite and encrypted Mock callbacks only."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from runtime.conversation.business import business_gateway
from runtime.conversation.control_approval import ControlApproval
from runtime.conversation.wecom import WeComAdapter, WeComConfig
from runtime.conversation.wecom_callback import WeComCallbackApp, WeComCallbackService, WeComDeliveryStore
from runtime.database.connection import connect, init_db
from runtime.scope.store import ScopeStore
from tests.runtime import test_wecom_adapter as protocol


class Outbound:
    def __init__(self):
        self.calls = []
        self.failure = None

    def send_text(self, sender, text):
        self.calls.append((sender, text))
        failure, self.failure = self.failure, None
        if failure == 'crash':
            raise SystemExit('synthetic interruption after sending claim')
        if failure == 'unknown':
            raise TimeoutError('synthetic uncertain send')


class PendingControlIdempotencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'mock.sqlite3'
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        init_db(self.db)
        self.scope = ScopeStore(self.db)
        self.a = self.scope.create('user', 'Synthetic A')
        self.b = self.scope.create('user', 'Synthetic B')
        self.foreign = self.scope.create('other', 'Foreign')
        self.command = '进入项目 ' + self.a.project_id[:8]
        self.protocol = protocol.WeComTests()
        self.callback_time = int(protocol.time.time())
        self.protocol.config = WeComConfig('synthetic-corp', 7, 'synthetic-token',
            base64.b64encode(b'0' * 32).decode().rstrip('='), 'synthetic-secret',
            {'alice': 'user', 'bob': 'user', 'charlie': 'other'})
        self.outbound = Outbound()
        self.reopen_service()

    def reopen_service(self, *, humanize=False):
        adapter = WeComAdapter(self.protocol.config, self.outbound)
        gateway = business_gateway(self.db, (adapter,), humanize=humanize)
        self.service = WeComCallbackService(adapter, WeComDeliveryStore(self.path), lambda: gateway)
        self.app = WeComCallbackApp(self.service)

    def callback(self, text, mid=None, sender='alice', process=True):
        mid = mid or uuid4().hex
        # A redelivery has the original CreateTime, even if the test crosses a second.
        with patch.object(protocol.time, 'time', return_value=self.callback_time):
            query, body = self.protocol.callback(text=text, msg_id=mid, sender=sender)
        self.assertEqual('200 OK', self.protocol.call_app(self.app, 'POST', query, body)[0])
        if process:
            self.service.process_one()
        return mid

    def approval(self, sender='alice'):
        row = self.db.execute('SELECT a.* FROM natural_control_approvals a '
            'JOIN conversation_sessions s ON s.harness_session_ref=a.session_id '
            'WHERE s.channel=? AND s.sender_ref=?', ('wecom', sender)).fetchone()
        return dict(row) if row else None

    def delivery(self, mid):
        return dict(self.db.execute('SELECT * FROM wecom_deliveries WHERE message_id=?', (mid,)).fetchone())

    def first(self, failure=None):
        self.outbound.failure = failure
        if failure == 'crash':
            with self.assertRaises(SystemExit):
                self.callback(self.command, 'first')
        elif failure == 'unknown':
            with self.assertLogs('runtime.conversation.wecom_callback', level='ERROR'):
                self.callback(self.command, 'first')
        else:
            self.callback(self.command, 'first')
        self.assertIsNone(self.scope.current('user'))
        return self.approval()

    def assert_repeat(self, before):
        self.assertEqual(before, self.approval(), 'repeat changed pending code, expiry or binding')
        self.assertIsNone(self.scope.current('user'))
        self.assertNotIn('影响预览', self.outbound.calls[-1][1])
        self.assertIn('已有待确认', self.outbound.calls[-1][1])

    def test_different_message_id_keeps_code_and_expiry(self):
        before = self.first()
        self.callback(self.command)
        self.assert_repeat(before)

    def test_same_message_id_deduplicates_before_gateway_and_send(self):
        before = self.first()
        self.callback(self.command, 'first')
        self.assertEqual(before, self.approval())
        self.assertEqual(1, len(self.outbound.calls))

    def test_sent_preview_is_immutable_after_distinct_repeat(self):
        before = self.first()
        original = self.delivery('first')
        message = tuple(self.db.execute("SELECT * FROM conversation_messages WHERE message_id='first'").fetchone())
        self.callback(self.command, 'repeat')
        self.assert_repeat(before)
        self.assertEqual(original, self.delivery('first'))
        self.assertEqual(message, tuple(self.db.execute("SELECT * FROM conversation_messages WHERE message_id='first'").fetchone()))
        self.assertEqual('sent', original['status'])
        self.assertEqual(1, sum('影响预览' in text for _, text in self.outbound.calls))

    def test_sending_preview_repeat_does_not_replay_or_relabel_original(self):
        before = self.first('crash')
        original = self.delivery('first')
        self.assertEqual('sending', original['status'])
        self.callback(self.command, 'repeat')
        self.assert_repeat(before)
        self.assertEqual(original, self.delivery('first'))
        self.assertEqual(1, sum('影响预览' in text for _, text in self.outbound.calls))

    def test_unknown_preview_repeat_does_not_replay_or_relabel_original(self):
        before = self.first('unknown')
        original = self.delivery('first')
        self.assertEqual('unknown', original['status'])
        self.callback(self.command, 'repeat')
        self.assert_repeat(before)
        self.assertEqual(original, self.delivery('first'))

    def test_sending_same_message_id_never_resends(self):
        before = self.first('crash')
        original = self.delivery('first')
        self.callback(self.command, 'first')
        self.assertEqual(before, self.approval())
        self.assertEqual(original, self.delivery('first'))
        self.assertEqual(1, len(self.outbound.calls))

    def test_unknown_same_message_id_never_resends(self):
        before = self.first('unknown')
        original = self.delivery('first')
        self.callback(self.command, 'first')
        self.assertEqual(before, self.approval())
        self.assertEqual(original, self.delivery('first'))
        self.assertEqual(1, len(self.outbound.calls))

    def test_same_message_id_with_changed_content_is_rejected(self):
        before = self.first()
        with patch.object(protocol.time, 'time', return_value=self.callback_time):
            query, body = self.protocol.callback(text='进入个人模式', msg_id='first')
        self.assertEqual('401 Unauthorized', self.protocol.call_app(self.app, 'POST', query, body)[0])
        self.assertEqual(before, self.approval())
        self.assertEqual(1, len(self.outbound.calls))

    def test_same_message_id_with_changed_timestamp_is_rejected(self):
        before = self.first()
        with patch.object(protocol.time, 'time', return_value=self.callback_time + 1):
            query, body = self.protocol.callback(text=self.command, msg_id='first')
        self.assertEqual('401 Unauthorized', self.protocol.call_app(self.app, 'POST', query, body)[0])
        self.assertEqual(before, self.approval())
        self.assertEqual(1, len(self.outbound.calls))

    def test_repeat_acknowledgement_failure_does_not_change_original_delivery(self):
        before = self.first()
        original = self.delivery('first')
        self.outbound.failure = 'unknown'
        with self.assertLogs('runtime.conversation.wecom_callback', level='ERROR'):
            self.callback(self.command, 'repeat')
        self.assert_repeat(before)
        self.assertEqual(original, self.delivery('first'))
        self.assertEqual('unknown', self.delivery('repeat')['status'])

    def test_original_code_consumes_once_after_repeated_command(self):
        before = self.first()
        self.callback(self.command)
        self.callback('确认操作 ' + before['approval_code'])
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)
        self.assertEqual('consumed', self.approval()['status'])
        mode = tuple(self.db.execute('SELECT * FROM user_mode').fetchone())
        self.callback('确认操作 ' + before['approval_code'])
        self.assertEqual(mode, tuple(self.db.execute('SELECT * FROM user_mode').fetchone()))
        self.assertIn('没有待确认', self.outbound.calls[-1][1])

    def test_same_confirmation_message_id_does_not_execute_or_send_twice(self):
        before = self.first()
        self.callback('确认操作 ' + before['approval_code'], 'confirm-once')
        mode = tuple(self.db.execute('SELECT * FROM user_mode').fetchone())
        calls = len(self.outbound.calls)
        self.callback('确认操作 ' + before['approval_code'], 'confirm-once')
        self.assertEqual(mode, tuple(self.db.execute('SELECT * FROM user_mode').fetchone()))
        self.assertEqual(calls, len(self.outbound.calls))
        self.assertEqual('consumed', self.approval()['status'])

    def test_repeat_reminds_original_target_and_code_without_new_preview(self):
        before = self.first()
        self.callback(self.command)
        self.assert_repeat(before)
        self.assertIn(self.a.name, self.outbound.calls[-1][1])
        self.assertIn('确认操作 ' + before['approval_code'], self.outbound.calls[-1][1])

    def test_cross_session_cannot_consume_reused_code(self):
        before = self.first()
        self.callback(self.command)
        self.callback('确认操作 ' + before['approval_code'], sender='bob')
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual(before, self.approval())

    def test_other_session_gets_its_own_preview(self):
        before = self.first()
        self.callback(self.command, sender='bob')
        self.assertEqual(before, self.approval())
        self.assertNotEqual(before['approval_code'], self.approval('bob')['approval_code'])
        self.assertIn('影响预览', self.outbound.calls[-1][1])

    def test_cross_user_cannot_consume_or_replace_pending(self):
        before = self.first()
        self.callback('确认操作 ' + before['approval_code'], sender='charlie')
        self.callback('进入项目 ' + self.foreign.project_id[:8], sender='charlie')
        self.assertEqual(before, self.approval())
        self.assertNotEqual(before['approval_code'], self.approval('charlie')['approval_code'])

    def test_different_operation_replaces_pending_and_rejects_old_code(self):
        old = self.first()
        self.callback('进入项目 ' + self.b.project_id[:8])
        new = self.approval()
        self.assertNotEqual(old['approval_code'], new['approval_code'])
        self.callback('确认操作 ' + old['approval_code'])
        self.assertIsNone(self.scope.current('user'))
        self.assertEqual(new, self.approval())

    def test_cancel_then_same_command_creates_fresh_preview(self):
        old = self.first()
        self.callback('取消')
        self.assertEqual('expired', self.approval()['status'])
        self.callback('确认操作 ' + old['approval_code'])
        self.assertIsNone(self.scope.current('user'))
        self.callback(self.command)
        self.assertNotEqual(old['approval_code'], self.approval()['approval_code'])
        self.assertIn('影响预览', self.outbound.calls[-1][1])

    def test_expired_preview_rejected_then_renewed_explicitly(self):
        old = self.first()
        future = datetime.now(timezone.utc) + timedelta(minutes=11)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None): return future
        with patch('runtime.conversation.control_approval.datetime', Clock):
            self.callback('确认操作 ' + old['approval_code'])
            self.assertIsNone(self.scope.current('user'))
            self.assertEqual('expired', self.approval()['status'])
            self.callback(self.command)
        self.assertNotEqual(old['approval_code'], self.approval()['approval_code'])
        self.assertGreater(self.approval()['expires_at'], old['expires_at'])

    def test_state_change_does_not_reuse_pending(self):
        old = self.first()
        self.scope.create('user', 'Changed synthetic state')
        self.callback('确认操作 ' + old['approval_code'])
        self.assertIsNone(self.scope.current('user'))
        self.callback(self.command)
        self.assertNotEqual(old['approval_code'], self.approval()['approval_code'])
        self.assertNotEqual(old['state_revision'], self.approval()['state_revision'])

    def test_mode_change_rejects_original_code(self):
        old = self.first()
        self.scope.select('user', self.b.project_id)
        self.callback('确认操作 ' + old['approval_code'])
        self.assertEqual(self.b.project_id, self.scope.current('user').project_id)
        self.assertEqual('expired', self.approval()['status'])

    def test_two_queued_distinct_ids_produce_one_preview(self):
        self.callback(self.command, 'one', process=False)
        self.callback(self.command, 'two', process=False)
        self.assertTrue(self.service.process_one())
        before = self.approval()
        self.assertTrue(self.service.process_one())
        self.assert_repeat(before)
        self.assertEqual(1, sum('影响预览' in text for _, text in self.outbound.calls))

    def test_restart_service_preserves_pending_identity(self):
        before = self.first()
        self.reopen_service()
        self.callback(self.command)
        self.assert_repeat(before)

    def test_natural_switch_repeat_preserves_original_pending(self):
        self.callback('切到Synthetic A项目')
        before = self.approval()
        self.callback('切到Synthetic A项目')
        self.assert_repeat(before)

    def test_fixed_and_natural_same_operation_share_pending(self):
        before = self.first()
        self.callback('切到Synthetic A项目')
        self.assert_repeat(before)

    def test_terminal_punctuation_is_not_a_new_operation(self):
        before = self.first()
        self.callback(self.command + '。')
        self.assert_repeat(before)

    def test_full_id_after_short_id_is_the_same_operation(self):
        before = self.first()
        self.callback('进入项目 ' + self.a.project_id)
        self.assert_repeat(before)

    def test_short_id_after_full_id_preserves_original_command(self):
        self.callback('进入项目 ' + self.a.project_id)
        before = self.approval()
        self.callback(self.command)
        self.assert_repeat(before)
        self.callback('确认操作 ' + before['approval_code'])
        self.assertEqual(self.a.project_id, self.scope.current('user').project_id)

    def test_natural_switch_after_full_id_uses_original_pending(self):
        self.callback('进入项目 ' + self.a.project_id)
        before = self.approval()
        self.callback('切到Synthetic A项目')
        self.assert_repeat(before)

    def test_compact_id_uses_original_pending(self):
        before = self.first()
        self.callback('进入项目' + self.a.project_id[:8])
        self.assert_repeat(before)

    def test_preview_store_is_idempotent_without_gateway(self):
        before = self.first()
        result = ControlApproval(self.db).preview(before['session_id'], 'user', self.command, None, canonical=True)
        self.assertEqual(before['approval_code'], result[0])
        self.assertEqual(before, self.approval())

    def test_repeat_does_not_extend_original_deadline(self):
        before = self.first()
        future = datetime.now(timezone.utc) + timedelta(minutes=9)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None): return future
        with patch('runtime.conversation.control_approval.datetime', Clock):
            self.callback(self.command)
        self.assert_repeat(before)

    def test_concurrent_store_previews_reuse_one_code(self):
        before = self.first()
        barrier = threading.Barrier(2)
        def run():
            db = connect(self.path)
            try:
                barrier.wait(timeout=5)
                return ControlApproval(db).preview(before['session_id'], 'user', self.command, None, canonical=True)[0]
            finally: db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run(), range(2)))
        self.assertEqual([before['approval_code']] * 2, results)
        self.assertEqual(before, self.approval())

    def test_incorrect_user_cannot_reuse_other_session_preview(self):
        before = self.first()
        self.assertIsNone(ControlApproval(self.db).preview(before['session_id'], 'other', self.command, None, canonical=True))
        self.assertEqual(before, self.approval())

    def test_expired_pending_repeated_command_does_not_reuse_old_code(self):
        old = self.first()
        future = datetime.now(timezone.utc) + timedelta(minutes=11)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None): return future
        with patch('runtime.conversation.control_approval.datetime', Clock):
            self.callback(self.command)
        self.assertNotEqual(old['approval_code'], self.approval()['approval_code'])
        self.assertIn('影响预览', self.outbound.calls[-1][1])

    def test_changed_state_repeated_command_does_not_reuse_old_code(self):
        old = self.first()
        self.scope.create('user', 'Another changed state')
        self.callback(self.command)
        self.assertNotEqual(old['approval_code'], self.approval()['approval_code'])
        self.assertNotEqual(old['state_revision'], self.approval()['state_revision'])
        self.assertIn('影响预览', self.outbound.calls[-1][1])

    def test_concurrent_first_previews_create_one_pending_identity(self):
        self.callback('当前模式')
        session = self.db.execute("SELECT harness_session_ref FROM conversation_sessions WHERE sender_ref='alice'").fetchone()[0]
        barrier = threading.Barrier(2)
        def run():
            db = connect(self.path)
            try:
                barrier.wait(timeout=5)
                return ControlApproval(db).preview(session, 'user', self.command, None, canonical=True)[0]
            finally: db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], self.approval()['approval_code'])
        self.assertEqual(1, self.db.execute('SELECT COUNT(*) FROM natural_control_approvals').fetchone()[0])

    def fixed_write_repeat(self, kind):
        if kind in ('personal', 'archive'):
            self.scope.select('user', self.a.project_id)
        command = {'personal': '进入个人模式', 'enter': self.command,
                   'create': '创建项目：Synthetic new', 'archive': '归档项目 ' + self.a.project_id[:8]}[kind]
        self.callback(command)
        before = self.approval()
        tables = ('projects', 'user_mode', 'automation_grants', 'personal_goals', 'personal_goal_tasks',
                  'project_context_entries', 'project_model_access', 'project_task_model_budgets')
        business = {t: [tuple(r) for r in self.db.execute('SELECT * FROM ' + t)] for t in tables}
        self.callback(command)
        self.assertEqual(before, self.approval())
        self.assertEqual(business, {t: [tuple(r) for r in self.db.execute('SELECT * FROM ' + t)] for t in tables})
        self.assertNotIn('影响预览', self.outbound.calls[-1][1])
        self.assertIn('已有待确认', self.outbound.calls[-1][1])


def _fixed_test(kind):
    def test(self): self.fixed_write_repeat(kind)
    return test


for _kind in ('personal', 'enter', 'create', 'archive'):
    setattr(PendingControlIdempotencyTests, 'test_fixed_' + _kind + '_repeat', _fixed_test(_kind))


if __name__ == '__main__': unittest.main()
