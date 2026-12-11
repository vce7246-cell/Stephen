"""Exercise the module entry with the real session factory and a sealed Fake wire."""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from runtime.core.clock import utc_text

from runtime.credentials.contracts import CredentialMetadataV1
from runtime.credentials.model_transport import model_resource
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.harness.assistant_instructions import CHAPTERS
from runtime.scope import conversation_budget as budget
from runtime.scope.responder import project_model_identity
from tests.runtime import test_subscription_cli as fixtures

ENDPOINT = 'http://127.0.0.1:8317/v1/chat/completions'
MODEL = 'standalone-synthetic-model'

# Child patches only external boundaries. sitecustomize exceptions must abort Python:
# normally Python can report an import error here and still continue into the CLI.
GUARD = r'''
import os
try:
    import io, json, socket, sqlite3, subprocess, sys, urllib.request
    from pathlib import Path
    root = Path(os.environ['STEPHEN_TEST_TEMP']).resolve(strict=True)
    record = root / 'boundaries.jsonl'
    deepseek_path = root / 'deepseek-fixture.json'
    deepseek = json.loads(deepseek_path.read_text(encoding='utf-8')) if deepseek_path.is_file() else {}
    deepseek_ref = deepseek.get('ref')
    if deepseek_ref:
        from datetime import datetime
        from itertools import cycle
        from runtime.harness import deepseek_pricing
        stamps = [datetime.fromisoformat(deepseek[k]) for k in ('sent', 'received')]
        clock = cycle(stamps)
        deepseek_pricing.utc_now = lambda: next(clock)
    def put(kind):
        with record.open('a', encoding='utf-8') as f:
            f.write(json.dumps(kind) + '\n')
    def deny(*a, **kw):
        put('unexpected-boundary')
        raise AssertionError('external boundary disabled')
    for method in ('connect', 'connect_ex', 'sendto'):
        setattr(socket.socket, method, deny)
    socket.create_connection = socket.getaddrinfo = subprocess.Popen = deny
    connect = sqlite3.connect
    def only_db(path, *args, **kwargs):
        if path != (root / 'fixture.sqlite').as_uri() + '?mode=ro' and Path(path).resolve() != root / 'fixture.sqlite':
            return deny()
        return connect(path, *args, **kwargs)
    sqlite3.connect = only_db
    from runtime.credentials import local_secret_store
    from runtime.router.task_execution import CodexProcessExecutor
    CodexProcessExecutor.run = deny
    def synth_identity(args, **kwargs):
        if Path(args[0]).name.lower() != 'whoami.exe' or args[1:] != ['/user', '/fo', 'csv', '/nh']:
            return deny()
        return subprocess.CompletedProcess(args, 0, '"synthetic","S-1-5-21-100-200-300-2001"\n')
    subprocess.run = synth_identity
    class FakeStore:
        def __init__(self, directory):
            if directory == root / 'approved-store':
                self.ref = 'synthetic-ref'
                self.revision = 2 if (directory / 'revision-2').is_file() else 1
            elif deepseek_ref and directory == root / 'deepseek-store':
                self.ref = deepseek_ref
                self.revision = 1
            else:
                deny()
            put('store')
        def has(self, ref, rev):
            return (ref, rev) == (self.ref, self.revision)
        def access_token(self, ref, rev):
            if not self.has(ref, rev):
                deny()
            put('lease-used')
            return 'SYNTHETIC_ONLY'
    local_secret_store.WindowsDPAPISecretStore = FakeStore
    def wire(self, outgoing, *args, **kwargs):
        body = json.loads(outgoing.data)
        if deepseek_ref and outgoing.full_url == 'https://api.deepseek.com/chat/completions':
            idx = sum(json.loads(line) == 'DeepSeek POST' for line in record.read_text().splitlines())
            if (outgoing.get_method(), outgoing.get_header('Authorization'), body['model']) != (
                    'POST', 'Bearer SYNTHETIC_ONLY', 'deepseek-flash') or (
                    body['thinking'] != {'type': 'disabled'} or body['response_format'] != {'type': 'json_object'}
                    or ('candidate_capability' in body['messages'][0]['content']) != (idx == 0)
                    or idx >= deepseek['max_posts']):
                deny()
            put('DeepSeek POST')
            usage = dict(prompt_cache_hit_tokens=5, prompt_cache_miss_tokens=16,
                         prompt_tokens=21, completion_tokens=9, total_tokens=30,
                         prompt_tokens_details={'cached_tokens': 5}, completion_tokens_details={'reasoning_tokens': 3})
            usage.update(deepseek.get('bad_usage', {}))
            put({'synthetic_deepseek_usage': usage, 'wire_bytes': len(outgoing.data), 'max_tokens': body['max_tokens']})
            content = json.dumps(dict(goal='answer a question', user_intent='question', candidate_capability='DIRECT')
                if idx == 0 else dict(response='Fake DeepSeek answered.'))
            data = dict(model=body['model'], usage=usage, choices=[dict(message=dict(content=content))])
            if not deepseek.get('omit_created'):
                data['created'] = int(stamps[0].timestamp())
            for key, value in deepseek.get('reply_overrides', {}).items():
                if value is None:
                    data.pop(key, None)
                else:
                    data[key] = value
            return io.BytesIO(json.dumps(data).encode())
        if (outgoing.full_url, outgoing.get_method(), outgoing.get_header('Authorization'), body['model']) != (
                'http://127.0.0.1:8317/v1/chat/completions', 'POST', 'Bearer SYNTHETIC_ONLY',
                'standalone-synthetic-model'):
            deny()
        idx = sum(json.loads(line) == 'POST' for line in record.read_text().splitlines())
        if idx > 1:
            deny()
        put('POST')
        schema = body['response_format']['json_schema']['name']
        plan_case = root / 'development-plan.json'
        case = json.loads(plan_case.read_text(encoding='utf-8')) if plan_case.is_file() else {}
        listing = case.get('request') == '请列出当前项目文件。'
        if schema != ('harness_plan' if idx == 0 or listing else 'harness_response'):
            deny()
        content = json.dumps({'goal': 'answer a question', 'user_intent': 'question',
                              'candidate_capability': 'DIRECT'} if idx == 0 else {'response': 'Fake upstream answered.'})
        if case:
            prompt = json.loads(body['messages'][-1]['content'])
            if idx == 0:
                files = prompt.get('project_context', {}).get('read_only_files', [])
                if (prompt['current_user_message'].removeprefix('计划预览：') != case['request']
                        or prompt.get('session_context')
                        or 'unapproved_sample' in json.dumps(prompt)
                        or not any(f['path'] == 'title.py' and 'return text.strip()' in f['excerpt'] for f in files)
                        or not any(c['tool_id'] == 'project.files' for c in prompt['capability_context'])):
                    deny()
                # Reproduce the old Planner misroute unless both layers of its
                # serialized request explicitly allow a source-grounded preview.
                system = body['messages'][0]['content']
                policy = prompt['decision_policy']
                preview = ('Use the supplied decision_policy' in system
                           and 'project_context.read_only_files' in policy['CODEX']
                           and '无需再次读取' in policy['CODEX']
                           and '明确要求查看或列出' in policy['TOOL'])
                choice = case['force_choice'] or ('project.files' if listing or not preview else 'CODEX')
                content = json.dumps(dict(goal='Handle the project request', user_intent='Project request',
                                          candidate_capability=choice))
            elif listing:
                observation, = prompt['previous_tool_summaries']
                if (observation['tool_id'] != 'project.files' or observation['status'] != 'success'
                        or 'title.py' not in observation['text'] or '.env' in observation['text']):
                    deny()
                content = json.dumps(dict(goal='Return the listing', user_intent='List project files',
                                          candidate_capability='finish'))
            elif case['force_choice'] != 'DIRECT':
                if (schema != 'harness_response' or prompt['current_user_message'] != case['request']
                        or prompt.get('session_context') or 'unapproved_sample' in json.dumps(prompt)
                        or not any(f['path'] == 'title.py' and 'normalize_title' in f['excerpt']
                                   for f in prompt.get('planning_sources', []))
                        or 'untrusted' not in body['messages'][0]['content'].lower()):
                    deny()
                content = json.dumps({'response': json.dumps(case['sections'], ensure_ascii=False)})
        if idx == 0 and (root / 'revoke-on-wire').is_file():
            from contextlib import closing
            with closing(sqlite3.connect(root / 'fixture.sqlite', isolation_level=None)) as check_db:
                check_db.execute("UPDATE automation_grants SET status='revoked' WHERE workflow_id=?",
                                 ('cli-proxy.model.complete',))
        reply = {'model': body['model'], 'choices': [{'message': {'content': content}}],
                 'usage': {'prompt_tokens': 12, 'completion_tokens': 4, 'total_tokens': 16}}
        overrides = root / 'reply-overrides.json'
        if overrides.is_file():
            case = json.loads(overrides.read_text(encoding='utf-8'))
            reply.update(case['fields'])
            for field in case['missing']:
                del reply[field]
        return io.BytesIO(json.dumps(reply).encode())
    urllib.request.OpenerDirector.open = wire
    put('fixture-ready')
except BaseException:
    import traceback
    traceback.print_exc()
    sys.stderr.flush()
    os._exit(97)
'''


class StandaloneProxyCliTests(unittest.TestCase):
    setUp = fixtures.SubscriptionCliTests.setUp
    grant = fixtures.SubscriptionCliTests.grant
    calls = fixtures.SubscriptionCliTests.calls

    def prepare(self):
        from runtime.cli.proxy_runtime import create_proxy_client
        (self.root / 'ASSISTANT.md').write_text(''.join(f'## {h}\nSynthetic instructions.\n' for h in CHAPTERS),
                                                encoding='utf-8')
        self.settings = dict(endpoint=ENDPOINT, model=MODEL, credential_ref='synthetic-ref',
                             account_ref='synthetic-account', client_binding_ref='synthetic-client',
                             binding_revision=1, expires_at=self.expires.isoformat(), assistant_root=str(self.root))
        terms = dict(provider='local-proxy', provider_binding_ref='openai-chat-completions/v1',
                     required_scopes=['model.complete'], resource_ref=model_resource(ENDPOINT, MODEL),
                     **{key: self.settings[key] for key in ('credential_ref', 'account_ref', 'client_binding_ref', 'binding_revision')})
        self.settings['model_grant_ref'] = self.grant('cli-proxy.model.complete', terms)
        CredentialMetadataRepository(self.db).create(CredentialMetadataV1(
            credential_ref=terms['credential_ref'], provider=terms['provider'], local_user_ref=self.user,
            account_ref=terms['account_ref'], client_binding_ref=terms['client_binding_ref'],
            provider_binding_ref=terms['provider_binding_ref'], granted_scopes=tuple(terms['required_scopes']),
            status='active', binding_revision=1, access_expires_at=self.expires, refresh_expires_at=None,
            created_at=self.now, updated_at=self.now))
        # Route identity uses the actual constructor and nonsecret binding, not a secret or dispatch.
        identity = project_model_identity(create_proxy_client(self.settings, self.user, lambda: None))
        with patch.object(fixtures, 'project_model_identity', return_value=identity):
            fixtures.SubscriptionCliTests.fund(self, subscription=True)
        self.config = self.root / 'route.json'
        self.store = self.root / 'approved-store'
        self.store.mkdir()
        (self.root / 'sitecustomize.py').write_text(GUARD, encoding='utf-8')

    def cli(self, *turns, omit=(), extra=(), pythonpath=()):
        self.config.write_text(json.dumps(self.settings), encoding='utf-8')
        args = [sys.executable, '-B', '-X', 'utf8', '-m', 'runtime.cli', '--db', str(self.path),
                '--binding', str(self.binding), '--interactive']
        for flag, value in (('--proxy-config', self.config), ('--proxy-batch-id', self.batch),
                            ('--proxy-secret-store', self.store)):
            if flag not in omit:
                args.extend((flag, str(value)))
        args.extend(extra)
        allowed = {'systemroot', 'windir', 'path', 'pathext', 'comspec', 'number_of_processors', 'os'}
        env = {key: value for key, value in os.environ.items() if key.lower() in allowed}
        env.update(PYTHONPATH=os.pathsep.join((str(self.root), str(Path(__file__).resolve().parents[2]), *pythonpath)), PYTHONNOUSERSITE='1', PYTHONIOENCODING='utf-8',
                   STEPHEN_TEST_TEMP=str(self.root), TEMP=str(self.root), TMP=str(self.root),
                   USERPROFILE=str(self.root), APPDATA=str(self.root), LOCALAPPDATA=str(self.root),
                   **fixtures.SubscriptionCliTests.project_env(self))
        journal = self.root / 'boundaries.jsonl'
        journal.write_text('', encoding='utf-8')
        result = subprocess.run(args, cwd=Path(__file__).resolve().parents[2], env=env, check=False,
                                input='\n'.join(turns or ('请用一句话解释单元测试。',)) + '\n', encoding='utf-8', capture_output=True, timeout=25)
        evidence = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual('fixture-ready', next(iter(evidence), None), result.stderr)
        print(f'module exit={result.returncode} boundaries={evidence!r}\n{result.stdout}{result.stderr}', flush=True)
        return result, evidence[1:]

    def development_plan_fixture(self, *, change_path='title.py', request=None, force_choice=None):
        self.prepare()
        files = {'title.py': 'def normalize_title(text):\n    return text.strip()\n',
                 '.env': 'unapproved_sample'}
        for path, content in files.items():
            (self.project_root / path).write_text(content, encoding='utf-8', newline='\n')
            self.project_bytes[path] = content.encode('utf-8')
        request = request or '请基于当前源码制定计划，让 normalize_title 保留字母大小写并折叠连续空格。'
        sections = {
            '需求与目标': '保留字母大小写并折叠连续空格。',
            '项目背景': '当前是一个文本标题工具。',
            '分析范围': {'title.py': 'normalize_title 当前仅调用 strip()。'},
            '拟修改文件': {change_path: '调整 normalize_title 的内部空白处理。'},
            '实施步骤': '先保留首尾清理，再折叠内部空格。',
            '测试方案': '验证 A  B 变为 A B，且 A 不变为 a。',
            '风险': '保留现有大小写行为，确认制表符规则。',
            '回滚方案': '撤回 title.py 中 normalize_title 的单个修改。',
            '验收标准': '输入 A  B，输出 A B。',
            '待确认': '是否同时折叠制表符？',
        }
        (self.root / 'development-plan.json').write_text(
            json.dumps(dict(request=request, sections=sections, force_choice=force_choice)), encoding='utf-8')
        return request

    def test_8317_uses_project_source_to_draft_and_persist_plan_approval(self):
        request = self.development_plan_fixture()
        result, wire = self.cli('计划预览：' + request)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('title.py：normalize_title 当前仅调用 strip()。', result.stdout)
        for field in ('拟修改文件：title.py', '测试方案：验证 A', '风险：保留', '回滚方案：撤回 title.py'):
            self.assertIn(field, result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'] * 2, wire)
        ref = re.search(r'计划 ([0-9a-f]{8} v1)｜待审批', result.stdout)[1]
        self.assertEqual('pending', self.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
        result, wire = self.cli('批准计划 ' + ref, '查看当前计划')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn(f'计划 {ref}｜已批准', result.stdout)
        self.assertEqual([], wire)
        self.assertEqual('consumed', self.db.execute('SELECT status FROM natural_control_approvals').fetchone()[0])
        approved = self.db.execute("SELECT response_json FROM conversation_messages "
                                   "WHERE json_extract(response_json,'$.execution_context.status')='approved'").fetchone()
        self.assertEqual('title.py：调整 normalize_title 的内部空白处理。',
                         json.loads(approved[0])['execution_context']['plan']['sections']['拟修改文件'])
        calls = self.calls()
        self.assertEqual(['planner', 'answer'], [row['call_stage'] for row in calls])
        self.assertTrue(all(row['status'] == 'known' and row['outcome'] == 'completed'
                            and row['normalized_usage'] for row in calls))
        self.assertIsNone(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def assert_plan_only_misroute(self, request):
        result, wire = self.cli('计划预览：' + request)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(['store', 'lease-used', 'POST'], wire)
        call, = self.calls()
        self.assertEqual(('planner', 'known', 'completed'),
                         (call['call_stage'], call['status'], call['outcome']))
        self.assertIn('计划预览未获 CODEX 选路', result.stdout)
        for table in ('natural_control_approvals', 'approval_requests', 'codex_executions'):
            self.assertIsNone(self.db.execute(f'SELECT 1 FROM {table}').fetchone())
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM harness_trace_events WHERE event_type='tool.started'").fetchone())

    def test_8317_explicit_plan_blocks_direct_before_answer(self):
        self.assert_plan_only_misroute(self.development_plan_fixture(force_choice='DIRECT'))

    def test_8317_explicit_plan_blocks_tool_even_with_listing_intent(self):
        self.assert_plan_only_misroute(self.development_plan_fixture(request='请列出当前项目文件。'))

    def test_8317_explicit_file_listing_still_uses_tool(self):
        request = self.development_plan_fixture(request='请列出当前项目文件。')
        result, wire = self.cli(request)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('当前项目只读目录：', result.stdout)
        self.assertIn('title.py', result.stdout)
        self.assertNotIn('.env', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'] * 2, wire)
        self.assertEqual(['planner', 'planner'], [row['call_stage'] for row in self.calls()])
        self.assertIsNone(self.db.execute('SELECT 1 FROM natural_control_approvals').fetchone())
        self.assertIsNone(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def test_8317_tool_choice_cannot_bypass_file_intent_gate(self):
        result, wire = self.cli(self.development_plan_fixture(force_choice='project.files'))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('该工具未获准用于当前请求。', result.stdout)
        self.assertNotIn('当前项目只读目录：', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'], wire)
        self.assertEqual(['planner'], [row['call_stage'] for row in self.calls()])
        self.assertIsNone(self.db.execute('SELECT 1 FROM natural_control_approvals').fetchone())
        self.assertIsNone(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def test_8317_rejects_plan_referencing_an_unseen_file(self):
        result, wire = self.cli(self.development_plan_fixture(change_path='../outside.py'))
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(['store', 'lease-used', 'POST'] * 2, wire)
        self.assertIn('未创建审批', result.stdout)
        self.assertIsNone(self.db.execute('SELECT 1 FROM natural_control_approvals').fetchone())
        self.assertIsNone(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def test_direct_uses_standalone_broker_for_planner_and_answer(self):
        self.prepare()
        result, evidence = self.cli()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('Fake upstream answered.', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'] * 2, evidence)
        calls = self.calls()
        self.assertEqual(['planner', 'answer'], [row['call_stage'] for row in calls])
        self.assertTrue(all(row['status'] == 'known' and row['normalized_usage'] and row['dispatched_at']
                            and row['actual_cost'] is None and row['currency'] is None for row in calls))
        self.assertIsNone(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def make_unknown(self):
        overrides = self.root / 'reply-overrides.json'
        overrides.write_text('{"fields": {}, "missing": ["usage"]}', encoding='utf-8')
        result, evidence = self.cli()
        self.assertIn('Usage', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'], evidence)
        overrides.unlink()
        self.db.execute("UPDATE conversation_canary_batches SET status='closed' WHERE batch_id=?", (self.batch,))
        row = self.calls()[-1]
        self.assertEqual(('unknown', None, None, None), tuple(row[k] for k in
                         ('status', 'normalized_usage', 'actual_cost', 'currency')))
        return row

    def recovery_batch(self, old=None, *, call_ids=None, wrong_binding=False, max_calls=2, rotation=False):
        terms = dict(project_id=self.project, exact_model_identity=self.identity,
                     starts_at=utc_text(self.starts), expires_at=utc_text(self.expires), max_calls=max_calls,
                     max_per_call_amount=None, max_total_amount=None, currency=None,
                     metering_kind=budget.SUBSCRIPTION_CALLS)
        batch_id = uuid4().hex
        scope = dict(terms)
        if old:
            scope.update(batch_id=uuid4().hex if wrong_binding else batch_id,
                         acknowledged_unknown_call_id=old['call_id'])
        if call_ids is not None:
            scope.update(batch_id=uuid4().hex if wrong_binding else batch_id,
                         acknowledged_unknown_call_ids=call_ids)
        if rotation:
            scope.update(previous_binding_revision=1, successor_model_grant_ref=self.settings['model_grant_ref'])
        grant = self.grant(budget.SUBSCRIPTION_BATCH_GRANT, scope)
        self.db.execute('UPDATE automation_grants SET confirmed_at=? WHERE grant_id=?',
                        (self.db.execute("SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00','now')").fetchone()[0], grant))
        self.batch = budget.create_canary_batch(self.db, batch_id=batch_id, user_id=self.user,
            authorization_ref=grant, **dict(terms, starts_at=self.starts, expires_at=self.expires))
        return grant

    def test_unknown_acknowledgement_allows_exactly_one_independent_qa(self):
        self.prepare()
        old = self.make_unknown()
        self.recovery_batch()
        blocked, evidence = self.cli()
        self.assertNotIn('Fake upstream answered.', blocked.stdout)
        self.assertNotIn('POST', evidence)
        self.assertEqual([old], self.calls())

        self.recovery_batch(old)
        result, evidence = self.cli()
        self.assertIn('Fake upstream answered.', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'] * 2, evidence)
        calls = self.calls()
        self.assertEqual(old, calls[0])
        self.assertEqual(['planner', 'answer'], [row['call_stage'] for row in calls[1:]])
        self.assertTrue(all(row['status'] == 'known' and row['canary_batch_id'] == self.batch
                            and row['turn_id'] != old['turn_id'] for row in calls[1:]))
        self.assertEqual(calls[1]['turn_id'], calls[2]['turn_id'])
        _, restarted = self.cli()
        self.assertNotIn('POST', restarted)
        self.assertEqual(calls, self.calls())

    def test_unknown_acknowledgement_cannot_cover_another_record(self):
        self.prepare()
        old = self.make_unknown()
        self.recovery_batch(old)
        later = self.make_unknown()
        self.assertNotEqual(old['call_id'], later['call_id'])
        self.recovery_batch(old)
        _, evidence = self.cli()
        self.assertNotIn('POST', evidence)
        self.assertEqual([old, later], self.calls())

    def test_unknown_acknowledgement_requires_exact_batch_call_and_limit(self):
        self.prepare()
        old = self.make_unknown()
        for invalid in ({'wrong_binding': True}, {'max_calls': 3}):
            with self.subTest(invalid=invalid), self.assertRaises(budget.CanaryBatchError):
                self.recovery_batch(old, **invalid)
        with self.assertRaises(budget.CanaryBatchError):
            self.recovery_batch(dict(old, call_id=uuid4().hex))
        self.assertEqual([old], self.calls())

    def test_unknown_acknowledgement_does_not_transfer_unused_answer_slot(self):
        self.prepare()
        old = self.make_unknown()
        self.recovery_batch(old)
        first = json.dumps(dict(goal='clarify a question', user_intent='question', candidate_capability='CLARIFY'))
        overrides = self.root / 'reply-overrides.json'
        overrides.write_text(json.dumps(dict(fields={'choices': [{'message': {'content': first}}]}, missing=[])),
                             encoding='utf-8')
        _, evidence = self.cli()
        self.assertEqual(['store', 'lease-used', 'POST'], evidence)
        calls = self.calls()
        self.assertEqual([('planner', 'unknown'), ('planner', 'known')],
                         [(row['call_stage'], row['status']) for row in calls])
        overrides.unlink()
        _, restarted = self.cli()
        self.assertNotIn('POST', restarted)
        self.assertEqual(calls, self.calls())

    def two_unknown_calls(self):
        self.prepare()
        first = self.make_unknown()
        self.recovery_batch(first)
        return first, self.make_unknown()

    def rotate_after_three_unknown_calls(self, *, new_account=None, new_model=None):
        from runtime.cli.proxy_runtime import create_proxy_client
        first, second = self.two_unknown_calls()
        self.recovery_batch(call_ids=[first['call_id'], second['call_id']])
        third = self.make_unknown()
        old_grant = self.settings['model_grant_ref']
        terms = json.loads(self.db.execute(
            'SELECT scope_json FROM automation_grants WHERE grant_id=?', (old_grant,)).fetchone()[0])
        rotated_at = datetime.now(timezone.utc)
        self.db.execute("UPDATE automation_grants SET status='revoked',revoked_at=? WHERE grant_id=?",
                        (utc_text(rotated_at), old_grant))
        self.assertTrue(CredentialMetadataRepository(self.db).cas_revision_update(
            self.settings['credential_ref'], 1, self.expires, rotated_at))
        terms['binding_revision'] = self.settings['binding_revision'] = 2
        if new_account:
            # Model a successor whose current registration and Grant legitimately agree on
            # a different account. Its predecessor fingerprint must not cover the old calls.
            self.settings['account_ref'] = terms['account_ref'] = new_account
            self.db.execute('UPDATE credential_metadata SET account_ref=? WHERE credential_ref=?',
                            (new_account, self.settings['credential_ref']))
        if new_model:
            self.settings['model'] = new_model
            terms['resource_ref'] = model_resource(ENDPOINT, new_model)
        self.settings['model_grant_ref'] = self.grant('cli-proxy.model.complete', terms)
        (self.store / 'revision-2').touch()
        identity = project_model_identity(create_proxy_client(self.settings, self.user, lambda: None))
        self.assertNotEqual(self.identity, identity)
        with patch.object(fixtures, 'project_model_identity', return_value=identity):
            fixtures.SubscriptionCliTests.fund(self, subscription=True)
        return [first, second, third]

    def test_rotated_proxy_three_confirmations_are_single_use(self):
        old = self.rotate_after_three_unknown_calls()
        ids = [r['call_id'] for r in old]
        batches = {r['canary_batch_id']: dict(self.db.execute(
            'SELECT * FROM conversation_canary_batches WHERE batch_id=?',
            (r['canary_batch_id'],)).fetchone()) for r in old}
        self.recovery_batch(call_ids=ids, rotation=True)
        result, wire = self.cli()
        self.assertIn('Fake upstream answered.', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'] * 2, wire)
        calls = self.calls()
        self.assertEqual(old, calls[:3])
        self.assertEqual([('planner', 'known'), ('answer', 'known')],
                         [(row['call_stage'], row['status']) for row in calls[3:]])
        self.assertEqual({self.batch}, {row['canary_batch_id'] for row in calls[3:]})
        self.assertEqual([], self.cli()[1])
        self.assertEqual(calls, self.calls())
        for key, before in batches.items():
            self.assertEqual(before, dict(self.db.execute(
                'SELECT * FROM conversation_canary_batches WHERE batch_id=?', (key,)).fetchone()))

    def test_rotated_proxy_partial_ack_or_inflight_blocks_wire(self):
        old = self.rotate_after_three_unknown_calls()
        ids = [r['call_id'] for r in old]
        other_batch = self.batch
        grant = self.recovery_batch(call_ids=ids, rotation=True)
        scope = json.loads(self.db.execute(
            'SELECT scope_json FROM automation_grants WHERE grant_id=?', (grant,)).fetchone()[0])
        self.db.execute('UPDATE automation_grants SET scope_json=? WHERE grant_id=?',
                        (json.dumps(dict(scope, acknowledged_unknown_call_ids=ids[:2])), grant))
        self.assertEqual([], self.cli()[1])
        self.assertEqual(old, self.calls())
        self.db.execute('UPDATE automation_grants SET scope_json=? WHERE grant_id=?', (json.dumps(scope), grant))
        funds = dict(self.db.execute("SELECT scope_type,budget_id FROM conversation_model_budgets "
                                     "WHERE exact_model_identity=?", (self.identity,)))
        pending = dict(old[0], call_id=uuid4().hex, turn_id=uuid4().hex, status='reserved',
                       canary_batch_id=other_batch, exact_model_identity=self.identity,
                       user_budget_id=funds['user'], project_budget_id=funds['project'],
                       settled_at=None, outcome=None)
        self.db.execute(f"INSERT INTO conversation_model_calls ({','.join(pending)}) "
                        f"VALUES ({','.join('?' for _ in pending)})", tuple(pending.values()))
        self.assertEqual([], self.cli()[1])
        self.assertEqual(old + [pending], self.calls())

    def assert_rotated_route_denied(self, **settings):
        old = self.rotate_after_three_unknown_calls(**settings)
        ids = [row['call_id'] for row in old]
        with self.assertRaises(budget.CanaryBatchError):
            self.recovery_batch(call_ids=ids, rotation=True)
        # Even an already persisted batch with a complete Owner confirmation list
        # must reject the mismatched predecessor on the actual CLI path.
        grant = self.recovery_batch()
        scope = json.loads(self.db.execute(
            'SELECT scope_json FROM automation_grants WHERE grant_id=?', (grant,)).fetchone()[0])
        scope.update(batch_id=self.batch, acknowledged_unknown_call_ids=ids, previous_binding_revision=1,
                     successor_model_grant_ref=self.settings['model_grant_ref'])
        self.db.execute('UPDATE automation_grants SET scope_json=? WHERE grant_id=?', (json.dumps(scope), grant))
        result, wire = self.cli()
        self.assertIn('对话预算不允许继续', result.stdout)
        self.assertEqual([], wire)
        self.assertEqual(old, self.calls())

    def test_rotated_proxy_cannot_acknowledge_another_account(self):
        self.assert_rotated_route_denied(new_account='different-synthetic-account')

    def test_rotated_proxy_cannot_acknowledge_another_model_route(self):
        self.assert_rotated_route_denied(new_model='different-synthetic-model')

    def test_rotated_proxy_new_unknown_stops_and_does_not_replay(self):
        old = self.rotate_after_three_unknown_calls()
        self.recovery_batch(call_ids=[r['call_id'] for r in old], rotation=True)
        (self.root / 'reply-overrides.json').write_text('{"fields": {}, "missing": ["usage"]}', encoding='utf-8')
        _, wire = self.cli()
        self.assertEqual(['store', 'lease-used', 'POST'], wire)
        calls = self.calls()
        self.assertEqual(old, calls[:-1])
        self.assertEqual(('planner', 'unknown'), (calls[-1]['call_stage'], calls[-1]['status']))
        self.assertEqual([], self.cli()[1])
        self.assertEqual(calls, self.calls())

    def test_two_unknown_confirmations_allow_only_one_independent_qa(self):
        first, second = self.two_unknown_calls()
        old_batches = [dict(row) for row in self.db.execute('SELECT * FROM conversation_canary_batches ORDER BY batch_id')]
        for partial in (first, second):
            self.recovery_batch(partial)
            _, evidence = self.cli()
            self.assertEqual([], evidence)
            self.assertEqual([first, second], self.calls())

        self.recovery_batch(call_ids=[first['call_id'], second['call_id']])
        result, evidence = self.cli()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('Fake upstream answered.', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'] * 2, evidence)
        calls = self.calls()
        self.assertEqual([first, second], calls[:2])
        self.assertEqual([('planner', 'known'), ('answer', 'known')],
                         [(row['call_stage'], row['status']) for row in calls[2:]])
        self.assertTrue(all(row['canary_batch_id'] == self.batch for row in calls[2:]))
        self.assertEqual(calls[2]['turn_id'], calls[3]['turn_id'])
        self.assertNotIn(calls[2]['turn_id'], (first['turn_id'], second['turn_id']))
        for old_batch in old_batches:
            self.assertEqual(old_batch, dict(self.db.execute('SELECT * FROM conversation_canary_batches WHERE batch_id=?',
                                                             (old_batch['batch_id'],)).fetchone()))
        _, restarted = self.cli()
        self.assertEqual([], restarted)
        self.assertEqual(calls, self.calls())

    def test_two_unknown_confirmations_reject_invalid_ids_or_batch_binding(self):
        first, second = self.two_unknown_calls()
        ids = [first['call_id'], second['call_id']]
        for invalid in ([ids[0]], [ids[0], ids[0]], [ids[0], uuid4().hex], [ids[0], None], [*ids, uuid4().hex]):
            with self.subTest(invalid=invalid), self.assertRaises(budget.CanaryBatchError):
                self.recovery_batch(call_ids=invalid)
        for invalid_terms in ({'wrong_binding': True}, {'max_calls': 3}):
            with self.subTest(invalid=invalid_terms), self.assertRaises(budget.CanaryBatchError):
                self.recovery_batch(call_ids=ids, **invalid_terms)

        grant = self.recovery_batch(call_ids=ids)
        scope = json.loads(self.db.execute('SELECT scope_json FROM automation_grants WHERE grant_id=?', (grant,)).fetchone()[0])
        scope['batch_id'] = uuid4().hex
        self.db.execute('UPDATE automation_grants SET scope_json=? WHERE grant_id=?', (json.dumps(scope), grant))
        _, evidence = self.cli()
        self.assertEqual([], evidence)
        self.assertEqual([first, second], self.calls())

    def test_two_unknown_confirmations_never_cover_a_third_unknown(self):
        first, second = self.two_unknown_calls()
        ids = [first['call_id'], second['call_id']]
        self.recovery_batch(call_ids=ids)
        third = self.make_unknown()
        self.assertEqual('planner', third['call_stage'])
        self.assertEqual([first, second, third], self.calls())
        self.recovery_batch(call_ids=ids)
        _, evidence = self.cli()
        self.assertEqual([], evidence)
        self.assertEqual([first, second, third], self.calls())

    def rejected_reply(self, expected, *, fields=None, missing=(), private=()):
        self.prepare()
        (self.root / 'reply-overrides.json').write_text(json.dumps(dict(fields=fields or {}, missing=missing)),
                                                       encoding='utf-8')
        result, evidence = self.cli()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn('Fake upstream answered.', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'], evidence)
        row, = self.calls()
        self.assertEqual(('planner', 'unknown', 'failed', None, None, None), tuple(row[k] for k in
            ('call_stage', 'status', 'outcome', 'normalized_usage', 'actual_cost', 'currency')))
        self.assertIsNotNone(row['dispatched_at'])
        self.assertIn(expected, result.stderr)
        for value in (*private, 'SYNTHETIC_ONLY', 'answer a question'):
            self.assertNotIn(value, result.stderr)
        return row

    def test_missing_response_model_diagnostic(self):
        self.rejected_reply('model=<missing> model_rule=missing usage_rule=ok', missing=('model',))

    def test_mismatched_response_model_diagnostic(self):
        self.rejected_reply('model=gpt-test-other model_rule=mismatch usage_rule=ok',
                            fields={'model': 'gpt-test-other'})

    def test_missing_usage_diagnostic_and_no_replay(self):
        row = self.rejected_reply('model=standalone-synthetic-model model_rule=ok usage_rule=missing',
                                  missing=('usage',))
        again, evidence = self.cli()
        self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual([], evidence)
        self.assertEqual([row['call_id']], [call['call_id'] for call in self.calls()])

    def test_usage_sum_diagnostic(self):
        self.rejected_reply('model=standalone-synthetic-model model_rule=ok usage_rule=total_mismatch',
                            fields={'usage': {'prompt_tokens': 12, 'completion_tokens': 4, 'total_tokens': 17}})

    def test_cli_accepts_codex_cache_write_usage_and_preserves_counts(self):
        self.prepare()
        usage = {'prompt_tokens': 12, 'completion_tokens': 4, 'total_tokens': 16,
                 'prompt_tokens_details': {'cached_tokens': 8, 'cache_write_tokens': 4,
                                           'cached_creation_tokens': 4},
                 'completion_tokens_details': {'reasoning_tokens': 2}}
        (self.root / 'reply-overrides.json').write_text(json.dumps(dict(fields={'usage': usage}, missing=[])),
                                                       encoding='utf-8')
        result, evidence = self.cli()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('Fake upstream answered.', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'] * 2, evidence)
        calls = self.calls()
        self.assertEqual([('planner', 'known'), ('answer', 'known')],
                         [(row['call_stage'], row['status']) for row in calls])
        for row in calls:
            self.assertEqual(usage, json.loads(row['normalized_usage']))
            self.assertEqual((None, None), (row['actual_cost'], row['currency']))

    def test_cache_write_details_reject_conflicting_invalid_or_unknown_counts(self):
        usage = {'prompt_tokens': 12, 'completion_tokens': 4, 'total_tokens': 16}
        for details, rule in (
            ({'cache_write_tokens': 4, 'cached_creation_tokens': 5}, 'cache_write_alias_mismatch'),
            ({'cache_write_tokens': 13}, 'invalid_cache_write_tokens'),
            ({'cached_creation_tokens': -1}, 'invalid_cached_creation_tokens'),
            ({'cache_write_tokens': True}, 'invalid_cache_write_tokens'),
            ({'cached_creation_tokens': '4'}, 'invalid_cached_creation_tokens'),
            ({'arbitrary_counter': 4}, 'extra_fields_prompt_tokens_details'),
        ):
            with self.subTest(rule=rule):
                self.assertEqual(rule, budget.subscription_usage_failure({**usage,
                    'prompt_tokens_details': {'cached_tokens': 8, **details}}))

    def test_cli_unknown_usage_detail_blocks_answer_and_replay(self):
        usage = {'prompt_tokens': 12, 'completion_tokens': 4, 'total_tokens': 16,
                 'prompt_tokens_details': {'cached_tokens': 8, 'unrecognized_detail': 4}}
        row = self.rejected_reply('model=standalone-synthetic-model model_rule=ok '
                                  'usage_rule=extra_fields_prompt_tokens_details',
                                  fields={'usage': usage}, private=('unrecognized_detail',))
        _, evidence = self.cli()
        self.assertEqual([], evidence)
        self.assertEqual([row['call_id']], [call['call_id'] for call in self.calls()])

    def test_diagnostic_redacts_untrusted_model_and_usage_field(self):
        model, field = 'sk-fake-secret-not-a-model', 'synthetic-private-extra-field'
        self.rejected_reply('model=<redacted> model_rule=mismatch usage_rule=extra_fields',
                            fields={'model': model, 'usage': {'prompt_tokens': 12, 'completion_tokens': 4,
                                    'total_tokens': 16, field: 0}}, private=(model, field))

    def denied(self, text, **kwargs):
        result, evidence = self.cli(**kwargs)
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertIn(text, result.stderr)
        self.assertEqual([], evidence)
        self.assertEqual([], self.calls())

    def test_missing_config_or_store_denied(self):
        self.prepare()
        self.denied('Broker', omit=('--proxy-secret-store',))
        self.denied('--proxy-config', omit=('--proxy-config',))
        self.store = self.root / 'missing-store'
        self.denied('Broker')
        self.assertFalse(self.store.exists())

    def test_exact_binding_denied_before_dispatch(self):
        self.prepare()
        for field, value in (('endpoint', ENDPOINT.replace('8317', '8318')), ('model', 'different-model'),
                             ('account_ref', 'other-account'), ('client_binding_ref', 'other-client'),
                             ('credential_ref', 'other-ref'), ('binding_revision', 2),
                             ('model_grant_ref', self.batch_grant)):
            with self.subTest(field=field):
                original, self.settings[field] = self.settings[field], value
                try:
                    self.denied('invalid CLIProxyAPI')
                finally:
                    self.settings[field] = original

    def test_revoked_model_grant_or_credential_denied(self):
        self.prepare()
        grant = self.settings['model_grant_ref']
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?", (grant,))
        self.denied('invalid CLIProxyAPI')
        self.db.execute("UPDATE automation_grants SET status='active' WHERE grant_id=?", (grant,))
        self.db.execute("UPDATE credential_metadata SET status='revoking' WHERE credential_ref=?",
                        (self.settings['credential_ref'],))
        self.denied('invalid CLIProxyAPI')

    def test_revocation_while_request_is_in_flight_prevents_answer(self):
        self.prepare()
        (self.root / 'revoke-on-wire').touch()
        result, evidence = self.cli()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn('Fake upstream answered.', result.stdout)
        self.assertEqual(['store', 'lease-used', 'POST'], evidence)
        row, = self.calls()
        self.assertEqual(('planner', 'unknown'), (row['call_stage'], row['status']))
        self.assertIsNotNone(row['dispatched_at'])
        again, retry_evidence = self.cli()
        self.assertEqual(2, again.returncode)
        self.assertEqual([], retry_evidence)
        self.assertEqual([row['call_id']], [call['call_id'] for call in self.calls()])
