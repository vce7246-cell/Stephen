"""Explicit local identities, temporary SQLite and deterministic model responses only."""
import copy
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

from runtime.cli.__main__ import execute, preview_control
from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.control import control_gateway
from runtime.database.connection import connect, init_db
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess
from runtime.scope.responder import project_model_identity
from runtime.scope.store import ScopeStore


class Model:
    model_id = 'synthetic-dialogue'
    provider_id = 'mock'

    def __init__(self):
        self.provider = SimpleNamespace(endpoint='http://127.0.0.1:1/v1', api_key='synthetic')
        self.responses, self.projects = [], []
        self.fail = False
        self.on_response = None

    def complete_response(self, request):
        self.responses.append(copy.deepcopy(request))
        if self.on_response:
            self.on_response()
        if self.fail:
            raise RuntimeError('synthetic unavailable')
        text = ('你想了解哪一方面？' if '介绍一下' in request['current_user_message'] else
                '可以，我们接着聊。')
        return json.dumps({'response': text}, ensure_ascii=False)

    def complete_plan(self, request):
        raise AssertionError('ordinary dialogue must not plan or call tools')

    def complete_control_intent(self, request):
        return json.dumps({'intent': 'other', 'reference': '', 'value': '', 'criteria': ''})

    def complete_project_response(self, request):
        self.projects.append(copy.deepcopy(request))
        ref = request['memories'][0]['memory_id']
        return json.dumps({'response': '我们可以围绕这项决定继续讨论。', 'source_refs': [ref]}, ensure_ascii=False)


class UnifiedConversationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.db = connect(Path(temp.name) / 'test.sqlite3'); init_db(self.db)
        self.addCleanup(self.db.close)
        self.user = 'synthetic-owner'; self.model = Model(); self.store = ScopeStore(self.db)
        self.preview_codes = {}
        self.authorize()

    def authorize(self):
        access = PersonalPrimaryAccess(self.db); key = route_key(self.model)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))

    def send(self, text, sender='cli-owner', channel='cli', model=True):
        response = execute(self.db, self.user, sender, text, None, None,
                           channel=channel, response_model=self.model if model else None,presentation=True)[0]
        row = self.db.execute('SELECT a.approval_code FROM natural_control_approvals a '
            'JOIN conversation_sessions s ON s.harness_session_ref=a.session_id '
            "WHERE s.channel=? AND s.sender_ref=? AND s.user_ref=? AND a.status='pending'",
            (channel, sender, self.user)).fetchone()
        if row:
            self.preview_codes[id(response)] = row[0]  # Inspect backend only; never expose in daily text.
        return response

    def confirm(self, response, sender='cli-owner', channel='cli'):
        code = self.preview_codes[id(response)]
        self.assertNotIn(code, response.text)
        command = '确认操作 ' + code
        _, scope, version, _ = preview_control(self.db, self.user, command)
        return execute(self.db, self.user, sender, command, uuid4().hex, command,
                       channel=channel, expected_mode=scope, expected_state=version,
                       response_model=self.model,presentation=True)[0]

    def project(self, name):
        p = self.store.create(self.user, name); self.store.select(self.user, p.project_id)
        self.store.save_memory(self.user, p.project_id, 'Decision', '决定', name + '私有约束')
        key = project_model_identity(self.model)
        self.assertTrue(self.store.confirm_model_access(self.user, p.project_id, key,
            self.store.preview_model_access(self.user, p.project_id, key)))
        return p

    def context_consent(self, sender='cli-owner', channel='cli'):
        response = self.send('开启连续对话', sender, channel)
        self.assertIn('确认', response.text)
        self.assertNotRegex(response.text, r'确认操作 [0-9a-f]{8}')
        return self.confirm(response, sender, channel)

    def test_cli_ordinary_chinese_uses_response_path(self):
        self.assertEqual('completed', self.send('你好，解释一下机器学习').status)
        self.assertEqual(1, len(self.model.responses))

    def test_cli_and_wecom_share_ordinary_response(self):
        cli = self.send('你好')
        phone = self.send('你好', 'phone-owner', 'wecom')
        self.assertEqual('completed', phone.status)
        self.assertEqual(cli.text, phone.text)
        self.assertEqual(2, len(self.model.responses))

    def test_no_primary_authorization_never_calls_model(self):
        PersonalPrimaryAccess(self.db).disable(self.user)
        self.send('你好')
        self.assertEqual([], self.model.responses)

    def test_single_question_grant_stays_minimal(self):
        self.send('解释量子'); self.send('再举个例子')
        self.assertEqual(2, len(self.model.responses))
        self.assertFalse(self.model.responses[-1]['session_context'])

    def test_context_preview_does_not_authorize_history(self):
        self.send('解释量子'); self.send('开启连续对话'); self.send('再举个例子')
        self.assertFalse(self.model.responses[-1]['session_context'])

    def test_context_confirm_enables_bounded_history(self):
        self.context_consent()
        self.send('介绍一下量子计算'); self.send('先解释它的基本原理')
        self.assertIn('介绍一下量子计算', str(self.model.responses[-1]['session_context']))
        self.assertIn('哪一方面', str(self.model.responses[-1]['session_context']))

    def test_new_gateway_recovers_same_session_context(self):
        self.context_consent(); self.send('解释量子')
        self.send('继续解释它')  # execute assembles a new gateway on every invocation.
        self.assertIn('解释量子', str(self.model.responses[-1]['session_context']))

    def test_context_is_not_shared_between_entry_sessions(self):
        self.context_consent(); self.send('解释量子')
        self.send('再举个例子', 'phone-owner', 'wecom')
        self.assertFalse(self.model.responses[-1]['session_context'])

    def test_context_revocation_preserves_single_question_permission(self):
        self.context_consent(); self.send('解释量子')
        self.confirm(self.send('停用连续对话'))
        self.send('再举个例子')
        self.assertFalse(self.model.responses[-1]['session_context'])
        self.assertTrue(PersonalPrimaryAccess(self.db).active(self.user, route_key(self.model)))

    def test_wrong_session_cannot_consume_context_approval(self):
        preview = self.send('开启连续对话')
        result = self.confirm(preview, 'phone-owner', 'wecom')
        self.assertNotEqual('completed', result.status)

    def test_project_answer_contains_current_project_only(self):
        a = self.project('甲'); self.send('请解释这项决定')
        b = self.project('乙'); self.send('请解释这项决定')
        self.assertNotIn('甲私有', str(self.model.projects[-1]))
        self.assertIn('乙私有', str(self.model.projects[-1]))
        self.store.select(self.user, a.project_id); self.send('请解释这项决定')
        self.assertNotIn('乙私有', str(self.model.projects[-1]))

    def test_project_conversation_history_is_scoped(self):
        a = self.project('甲'); self.context_consent(); self.send('请解释甲的理由')
        self.send('那它的风险呢')
        self.assertIn('甲的理由', str(self.model.projects[-1].get('conversation_history')))
        self.project('乙'); self.context_consent(); self.send('请解释乙的理由')
        self.assertNotIn('甲的理由', str(self.model.projects[-1]))
        self.store.select(self.user, a.project_id); self.send('继续解释理由')
        self.assertNotIn('乙的理由', str(self.model.projects[-1]))

    def test_missing_project_grant_never_calls_model(self):
        p = self.store.create(self.user, '未授权'); self.store.select(self.user, p.project_id)
        self.send('请解释这项决定'); self.assertEqual([], self.model.projects)

    def test_mode_switch_requires_preview_and_confirmation(self):
        p = self.project('甲'); self.store.select(self.user, None)
        response = self.send('切到甲项目')
        self.assertIsNone(self.store.current(self.user))
        self.confirm(response)
        self.assertEqual(p.project_id, self.store.current(self.user).project_id)

    def test_ambiguous_mode_can_be_clarified_by_name(self):
        self.project('甲'); self.project('乙'); self.store.select(self.user, None)
        response = self.send('切换项目')
        self.assertIn('项目', response.text)
        response = self.send('甲')
        self.assertIn('确认', response.text)
        self.assertIsNone(self.store.current(self.user))
        self.confirm(response)
        self.assertEqual('甲', self.store.current(self.user).name)

    def test_ordinary_provider_failure_is_not_retried(self):
        self.model.fail = True
        self.assertNotEqual('completed', self.send('你好').status)
        self.assertEqual(1, len(self.model.responses))

    def test_default_project_context_view_hides_json_and_internal_ids(self):
        p = self.project('甲')
        response = self.send('当前项目上下文')
        self.assertNotIn(p.project_id, response.text)
        self.assertNotIn('"project_id"', response.text)
        technical = self.send('查看技术细节：当前项目上下文')
        self.assertIn(p.project_id, technical.text)

    def test_actionable_confirmation_code_stays_in_backend(self):
        preview = self.send('开启连续对话')
        self.assertRegex(self.preview_codes[id(preview)], r'^[0-9a-f]{8}$')
        self.assertNotIn(self.preview_codes[id(preview)], preview.text)
        self.assertIn('确认', preview.text)

    def test_tools_are_not_granted_by_ordinary_conversation(self):
        before = self.db.execute('SELECT count(*) FROM schedules').fetchone()[0]
        result = self.send('帮我读取邮件然后发送给同事')
        self.assertNotEqual('completed', result.status)
        self.assertEqual([], self.model.responses)
        self.assertEqual(before, self.db.execute('SELECT count(*) FROM schedules').fetchone()[0])

    def test_bound_factory_rejects_other_authenticated_user(self):
        from runtime.conversation.business import business_gateway
        gw = business_gateway(self.db, (LocalMockAdapter({'intruder': 'other'}, channel='wecom'),),
                              user_ref=self.user, response_model=self.model)
        result = gw.receive('wecom', {'message_id': uuid4().hex, 'sender_ref': 'intruder',
            'conversation_ref': 'test', 'text': '你好', 'received_at': datetime.now(timezone.utc).isoformat()})
        self.assertNotEqual('completed', result.status)
        self.assertEqual([], self.model.responses)

    def test_expired_context_confirmation_cannot_enable_grant(self):
        preview = self.send('开启连续对话')
        self.db.execute("UPDATE natural_control_approvals SET expires_at=?",
                        ((datetime.now(timezone.utc)-timedelta(seconds=30)).isoformat(),))
        with self.assertRaises(ValueError):
            self.confirm(preview)
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM automation_grants').fetchone()[0])

    def test_cancel_context_preview_prevents_confirmation(self):
        preview = self.send('开启连续对话')
        self.assertIn('取消',self.send('取消').text)
        with self.assertRaises(ValueError):
            self.confirm(preview)
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM automation_grants').fetchone()[0])

    def test_expired_context_grant_never_sends_history(self):
        self.context_consent(); self.send('解释量子')
        self.db.execute("UPDATE automation_grants SET expires_at=?",
                        ((datetime.now(timezone.utc)-timedelta(seconds=30)).isoformat(),))
        self.send('继续解释')
        self.assertFalse(self.model.responses[-1]['session_context'])

    def test_history_is_bounded_and_oldest_turns_are_omitted(self):
        self.context_consent()
        for n in range(9): self.send('解释概念编号'+str(n))
        request=self.model.responses[-1]
        self.assertLessEqual(len(request['session_context']),8)
        self.assertNotIn('概念编号0',str(request))

    def test_primary_revocation_during_response_discards_answer(self):
        self.model.on_response=lambda:PersonalPrimaryAccess(self.db).disable(self.user)
        result=self.send('你好')
        self.assertEqual('blocked',result.status)
        self.assertNotIn('接着聊',result.text)
        self.assertEqual(1,len(self.model.responses))

    def test_context_revocation_during_response_discards_answer(self):
        self.context_consent()
        self.model.on_response=lambda:self.db.execute("UPDATE automation_grants SET status='revoked'")
        result=self.send('你好')
        self.assertEqual('blocked',result.status)
        self.assertNotIn('接着聊',result.text)

    def test_model_identity_change_never_borrows_old_access(self):
        self.context_consent();self.send('解释量子')
        self.model.provider.api_key='different-synthetic-key'
        result=self.send('你好')
        self.assertNotEqual('completed',result.status)
        self.assertEqual(1,len(self.model.responses))

    def test_scope_change_invalidates_pending_context_confirmation(self):
        preview=self.send('开启连续对话')
        self.project('甲')
        with self.assertRaises(ValueError):
            self.confirm(preview)
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM automation_grants').fetchone()[0])

    def test_consumed_context_approval_cannot_create_second_grant(self):
        preview=self.send('开启连续对话');self.confirm(preview)
        with self.assertRaises(ValueError):
            self.confirm(preview)
        self.assertEqual(1,self.db.execute('SELECT count(*) FROM automation_grants').fetchone()[0])

    def test_technical_detail_wrapper_cannot_execute_writes(self):
        result=self.send('查看技术细节：创建目标：越权')
        self.assertNotEqual('completed',result.status)
        self.assertEqual(0,self.db.execute('SELECT count(*) FROM personal_goals').fetchone()[0])

    def test_explicit_database_does_not_leak_other_runtime_history(self):
        self.context_consent();self.send('解释量子')
        other=UnifiedConversationTests();other.setUp();self.addCleanup(other.doCleanups)
        other.send('再举个例子')
        self.assertFalse(other.model.responses[-1]['session_context'])

    def test_personal_project_personal_never_mixes_dialogue(self):
        self.context_consent();self.send('解释量子')
        self.project('甲');self.context_consent();self.send('请解释甲的理由')
        self.store.select(self.user,None);self.send('再举个例子')
        self.assertIn('解释量子',str(self.model.responses[-1]))
        self.assertNotIn('甲的理由',str(self.model.responses[-1]))

    def test_cli_entry_uses_readable_output(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from runtime.cli.__main__ import main
        project=self.project('甲')
        binding=Path(self.db.execute('PRAGMA database_list').fetchone()['file']).parent/'binding.json'
        binding.write_text(json.dumps({'windows_sid':'S-1-5-21-100','user_ref':self.user}))
        output=StringIO()
        with patch('runtime.cli.__main__.windows_sid',return_value='S-1-5-21-100'),redirect_stdout(output):
            self.assertEqual(0,main(['--db',self.db.execute('PRAGMA database_list').fetchone()['file'],
                                     '--binding',str(binding),'当前项目上下文']))
        self.assertNotIn('"project_id"',output.getvalue())
        self.assertNotIn(project.project_id,output.getvalue())
        self.assertNotIn('completed',output.getvalue())

    def test_wecom_control_app_uses_shared_factory_with_explicit_identity(self):
        import base64
        from runtime.conversation.wecom import WeComConfig,VerifiedWeComText
        from runtime.conversation.wecom_dev import create_app
        config=WeComConfig('synthetic-corp',1,'synthetic-token',
                          base64.b64encode(b'x'*32).decode().rstrip('='),'synthetic-secret',{'owner':self.user})
        with patch('runtime.conversation.wecom_dev.model_client',return_value=self.model), \
             patch('runtime.conversation.wecom_dev.load_model_settings',return_value={'RESPONSE_MODEL':'synthetic'}), \
             patch('runtime.conversation.wecom_dev.WeComCallbackService') as service:
            create_app(Path(self.db.execute('PRAGMA database_list').fetchone()['file']),None,
                       control_only=True,models_path=Path('explicit-synthetic.env'),wecom_config=config)
            gw=service.call_args.args[2]()
            self.addCleanup(gw.store.db.close)
            result=gw.receive('wecom',VerifiedWeComText(uuid4().hex,'owner','你好',datetime.now(timezone.utc).isoformat()))
            self.assertEqual('completed',result.status)
            self.assertEqual(1,len(self.model.responses))

    def test_provider_chinese_instruction_keeps_schema_and_snapshot(self):
        from runtime.harness.llm_client import OpenAICompatibleProvider,RESPONSE_SCHEMA
        p=OpenAICompatibleProvider('http://127.0.0.1:1/v1','synthetic','synthetic')
        request=p._request_body({'current_user_message':'你好'},RESPONSE_SCHEMA,100)
        self.assertIn('friendly Chinese',request['messages'][0]['content'])
        self.assertIn('<assistant_snapshot>',request['messages'][0]['content'])
        self.assertEqual('json_schema',request['response_format']['type'])

    def test_wecom_model_only_uses_same_confirmed_context_dialogue(self):
        import base64
        from runtime.conversation.wecom import WeComConfig,VerifiedWeComText
        from runtime.conversation.wecom_dev import create_app
        config=WeComConfig('synthetic-corp',1,'synthetic-token',
                          base64.b64encode(b'x'*32).decode().rstrip('='),'synthetic-secret',{'owner':self.user})
        database=Path(self.db.execute('PRAGMA database_list').fetchone()['file'])
        with patch('runtime.conversation.wecom_dev.WeComConfig.from_environment',return_value=config),patch(
                'runtime.conversation.wecom_dev.model_client',return_value=self.model),patch(
                'runtime.conversation.wecom_dev.planner_fallback_client',return_value=None),patch(
                'runtime.conversation.wecom_dev.load_model_settings',return_value={}):
            _,service=create_app(database,None,model_only=True)
            gateway=service.gateway_factory();self.addCleanup(gateway.store.db.close)
            def send(text):
                return gateway.receive('wecom',VerifiedWeComText(uuid4().hex,'owner',text,datetime.now(timezone.utc).isoformat()))
            pending=send('开启连续对话')
            self.assertNotRegex(pending.text, r'确认操作 [0-9a-f]{8}')
            self.assertEqual('completed',send('确认').status)
            send('介绍一下量子计算')
            self.assertEqual('completed',send('先解释它的基本原理').status)
            self.assertIn('介绍一下量子计算',str(self.model.responses[-1]['session_context']))

    def test_duplicate_clarification_message_keeps_original_identity(self):
        self.project('甲');self.store.select(self.user,None);self.send('切换项目')
        def request():
            return execute(self.db,self.user,'cli-owner','甲','duplicate-choice-001',None,
                           response_model=self.model,presentation=True)[0]
        first=request();second=request()
        self.assertEqual(first,second)
        self.assertIsNone(self.store.current(self.user))

    def test_personal_scope_change_during_response_discards_answer(self):
        project=self.store.create(self.user,'甲')
        self.model.on_response=lambda:self.store.select(self.user,project.project_id)
        result=self.send('解释量子')
        self.assertNotEqual('completed',result.status)
        self.assertNotIn('我们接着聊',result.text)

    def test_project_scope_change_during_response_discards_answer(self):
        self.project('甲');other=self.store.create(self.user,'乙')
        original=self.model.complete_project_response
        def switching(request):
            response=original(request)
            self.store.select(self.user,other.project_id)
            return response
        self.model.complete_project_response=switching
        result=self.send('请解释这项决定')
        self.assertNotEqual('completed',result.status)
        self.assertNotIn('我们可以围绕',result.text)
