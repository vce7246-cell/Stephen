"""Fixed project/mode writes share session-bound approval; temporary databases only."""
import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from runtime.cli.__main__ import execute, preview_control
from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.business import business_gateway
from runtime.conversation.wecom import WeComAdapter, WeComConfig
from runtime.conversation.wecom_callback import WeComCallbackApp, WeComCallbackService, WeComDeliveryStore
from runtime.database.connection import connect, init_db
from runtime.scope.store import ScopeStore
from tests.runtime import test_wecom_adapter as protocol


class ProjectModeWriteConfirmationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'synthetic.sqlite3'
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        init_db(self.db)
        self.user = 'synthetic-owner'
        self.store = ScopeStore(self.db)
        self.a = self.store.create(self.user, 'Synthetic A')
        self.b = self.store.create(self.user, 'Synthetic B')
        self.other = self.store.create('other-user', 'Foreign project')
        self.gateway = business_gateway(self.db, (LocalMockAdapter(
            {'phone-a': self.user, 'phone-b': self.user, 'foreign': 'other-user'}, channel='wecom'),), humanize=False)

    def phone(self, text, sender='phone-a'):
        return self.gateway.receive('wecom', {'message_id': uuid4().hex, 'sender_ref': sender,
            'conversation_ref': sender, 'text': text, 'received_at': datetime.now(timezone.utc).isoformat()})

    def business(self):
        # Preview/session/delivery audits may change; business objects and permissions may not.
        tables = ('projects', 'user_mode', 'project_context_entries', 'project_memories',
                  'personal_goals', 'personal_goal_tasks', 'agent_handoffs', 'project_model_access',
                  'automation_grants', 'project_task_executions', 'project_task_model_budgets')
        return {t: sorted(tuple(r) for r in self.db.execute('SELECT * FROM ' + t)) for t in tables}

    def operation(self, kind):
        self.store.select(self.user, self.a.project_id if kind in ('personal', 'archive') else None)
        return {'personal': '进入个人模式', 'enter': '进入项目 ' + self.a.project_id[:8],
                'create': '创建项目：Synthetic new', 'archive': '归档项目 ' + self.a.project_id[:8]}[kind]

    def preview(self, command, send=None):
        before = self.business()
        response = (send or self.phone)(command)
        self.assertEqual('waiting_input', response.status, response.text)
        self.assertIn('影响预览', response.text)
        self.assertIn(command, response.text)
        self.assertEqual(before, self.business(), 'preview changed business state')
        code = re.search(r'确认操作 ([0-9a-f]{8})', response.text)
        self.assertIsNotNone(code, response.text)
        row = self.db.execute('SELECT * FROM natural_control_approvals WHERE approval_code=?',
                              (code[1],)).fetchone()
        self.assertEqual(self.user, row['user_ref'])
        self.assertEqual('pending', row['status'])
        self.assertTrue(row['state_revision'])
        self.assertEqual(command, row['command'])
        return code[1]

    def assert_applied(self, kind):
        current = self.store.current(self.user)
        if kind in ('personal', 'archive', 'create'):
            self.assertIsNone(current)
        else:
            self.assertEqual(self.a.project_id, current.project_id)
        self.assertEqual(kind == 'archive', next(p for p in self.store.projects(self.user)
                                               if p.project_id == self.a.project_id).status == 'archived')
        self.assertEqual(kind == 'create', any(p.name == 'Synthetic new' for p in self.store.projects(self.user)))

    def matrix(self, kind, scenario):
        command = self.operation(kind)
        code = self.preview(command)
        if scenario == 'preview':
            self.assertEqual(1, self.db.execute("SELECT count(*) FROM natural_control_approvals WHERE status='pending'").fetchone()[0])
            return
        if scenario == 'confirm_once':
            self.assertEqual('completed', self.phone('确认操作 ' + code).status)
            self.assert_applied(kind)
            after = self.business()
            self.assertEqual('waiting_input', self.phone('确认操作 ' + code).status)
            self.assertEqual(after, self.business())
            return
        if scenario == 'cross_session':
            before = self.business()
            self.assertEqual('waiting_input', self.phone('确认操作 ' + code, 'phone-b').status)
            self.assertEqual(before, self.business())
            self.assertEqual('completed', self.phone('确认操作 ' + code).status)
            self.assert_applied(kind)
            return
        if scenario == 'cross_user':
            before = self.business()
            self.assertEqual('waiting_input', self.phone('确认操作 ' + code, 'foreign').status)
            self.assertEqual(before, self.business())
            self.assertEqual('pending', self.db.execute('SELECT status FROM natural_control_approvals WHERE approval_code=?', (code,)).fetchone()[0])
            return
        if scenario == 'cancel':
            before = self.business()
            self.assertIn('已取消', self.phone('取消').text)
            self.assertEqual(before, self.business())
        elif scenario == 'mode_changed':
            self.store.select(self.user, self.b.project_id)
        elif scenario == 'state_changed':
            self.store.create(self.user, 'Another synthetic project')
        before = self.business()
        if scenario == 'expired':
            future = datetime.now(timezone.utc) + timedelta(minutes=11)
            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return future
            with patch('runtime.conversation.control_approval.datetime', Clock):
                response = self.phone('确认操作 ' + code)
        else:
            response = self.phone('确认操作 ' + code)
        self.assertEqual('waiting_input', response.status, response.text)
        self.assertEqual(before, self.business())
        self.assertEqual('expired', self.db.execute('SELECT status FROM natural_control_approvals WHERE approval_code=?', (code,)).fetchone()[0])

    def cli_case(self, kind):
        command = self.operation(kind)
        before = self.business()
        _, scope, state, _ = preview_control(self.db, self.user, command)
        self.assertEqual(before, self.business())
        response, _ = execute(self.db, self.user, 'synthetic-cli', command, uuid4().hex,
                              command, expected_mode=scope, expected_state=state)
        self.assertEqual('completed', response.status, response.text)
        self.assert_applied(kind)

    def protocol_case(self, kind):
        command = self.operation(kind)
        p = protocol.WeComTests()
        p.config = WeComConfig('synthetic-corp', 7, 'synthetic-callback-token',
            base64.b64encode(b'0' * 32).decode().rstrip('='), 'synthetic-app-secret', {'alice': self.user})
        outbound = protocol.Outbound()
        adapter = WeComAdapter(p.config, outbound)
        gateway = business_gateway(self.db, (adapter,), user_ref=self.user, humanize=False)
        service = WeComCallbackService(adapter, WeComDeliveryStore(self.path), lambda: gateway)
        app = WeComCallbackApp(service)
        def send(text):
            query, body = p.callback(text=text, msg_id=uuid4().hex)
            self.assertEqual('200 OK', p.call_app(app, 'POST', query, body)[0])
            self.assertTrue(service.process_one())  # No Listener/thread/socket is started.
            from types import SimpleNamespace
            row = self.db.execute('SELECT response_json FROM conversation_messages ORDER BY rowid DESC LIMIT 1').fetchone()
            import json
            return SimpleNamespace(**json.loads(row[0]))
        code = self.preview(command, send)
        self.assertEqual('completed', send('确认操作 ' + code).status)
        self.assert_applied(kind)
        self.assertEqual(2, len(outbound.calls))

    def test_wrong_code_does_not_consume_pending(self):
        code = self.preview(self.operation('create'))
        wrong = '00000000' if code != '00000000' else 'ffffffff'
        before = self.business()
        self.assertEqual('waiting_input', self.phone('确认操作 ' + wrong).status)
        self.assertEqual(before, self.business())
        self.assertEqual('completed', self.phone('确认操作 ' + code).status)

    def test_new_preview_replaces_old_confirmation(self):
        old = self.preview(self.operation('create'))
        new = self.preview('创建项目：Replacement')
        before = self.business()
        self.assertEqual('waiting_input', self.phone('确认操作 ' + old).status)
        self.assertEqual(before, self.business())
        self.assertEqual('completed', self.phone('确认操作 ' + new).status)
        self.assertFalse(any(p.name == 'Synthetic new' for p in self.store.projects(self.user)))

    def test_compact_project_id_requires_confirmation(self):
        code = self.preview('进入项目' + self.a.project_id[:8])
        self.assertEqual('completed', self.phone('确认操作 ' + code).status)
        self.assertEqual(self.a.project_id, self.store.current(self.user).project_id)

    def test_full_project_id_requires_confirmation(self):
        code = self.preview('进入项目 ' + self.a.project_id)
        self.assertEqual('completed', self.phone('确认操作 ' + code).status)
        self.assertEqual(self.a.project_id, self.store.current(self.user).project_id)

    def test_ascii_create_and_cancel_alias(self):
        code = self.preview('创建项目:Synthetic ascii')
        before = self.business()
        self.assertIn('已取消', self.phone('取消本次操作').text)
        self.assertEqual('waiting_input', self.phone('确认操作 ' + code).status)
        self.assertEqual(before, self.business())

    def test_cli_create_sentence_stop_keeps_existing_confirmation(self):
        command = '创建项目：Synthetic punctuation。'
        _, scope, state, _ = preview_control(self.db, self.user, command)
        response, _ = execute(self.db, self.user, 'synthetic-cli', command, uuid4().hex,
                              command, expected_mode=scope, expected_state=state)
        self.assertEqual('completed', response.status, response.text)
        self.assertTrue(any(p.name == 'Synthetic punctuation' for p in self.store.projects(self.user)))


def _matrix_test(kind, scenario):
    def test(self):
        self.matrix(kind, scenario)
    return test


def _entry_test(kind, entry):
    def test(self):
        getattr(self, entry + '_case')(kind)
    return test


for _kind in ('personal', 'enter', 'create', 'archive'):
    for _scenario in ('preview', 'confirm_once', 'cancel', 'cross_session', 'cross_user',
                      'expired', 'mode_changed', 'state_changed'):
        setattr(ProjectModeWriteConfirmationTests, 'test_' + _kind + '_' + _scenario,
                _matrix_test(_kind, _scenario))
    for _entry in ('cli', 'protocol'):
        setattr(ProjectModeWriteConfirmationTests, 'test_' + _kind + '_' + _entry,
                _entry_test(_kind, _entry))
