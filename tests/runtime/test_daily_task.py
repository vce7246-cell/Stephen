"""Daily Task bindings on a local Git fixture. No provider or external executor."""

import json
import os
import re
import subprocess
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from runtime.cli.daily_task import DailyTaskFlow, is_task_control
from runtime.cli.task_scope import TaskScope
from runtime.database.connection import connect
from runtime.router.orchestration import CodexOrchestrationService
from tests.runtime import test_codex_task_execution as fixtures
from tests.runtime.test_codex_orchestration import ControlledExecutor


class DailyTaskTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.CodexTaskExecutionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.db, self.session = self.f.db, self.f.session
        self.user, self.project = self.f.f.user, self.f.f.project.project_id
        self.db.execute('INSERT INTO conversation_sessions VALUES (?,?,?,?,?,?)',
                        ('cli', self.session, 'sid', self.user, self.session, 'now'))
        self.plan = dict(plan_id='1234abcd', version=1, project_id=self.project, request='让 VALUE 等于 1',
                         sections={'拟修改文件': 'app.py：修改常量。', '验收标准': '值为 1。'}, write_files=['app.py'])
        self.save_plan('approved')
        (self.f.root / 'app.py').write_text('VALUE = 0\n')
        (self.f.root / 'untracked.txt').unlink()
        self.scope = TaskScope(self.f.f.task.goal_id,
                               subprocess.check_output(['git', '-C', self.f.root, 'rev-parse', 'HEAD'], text=True).strip(),
                               ('app.py',), ('test_app',), 30)
        self.addCleanup(patch.stopall)
        patch('runtime.cli.daily_task.load_task_scope', side_effect=lambda *args: self.scope).start()
        # Patch one environment key, preserving inherited Windows empty Git settings.
        project_roots = json.dumps({self.project: str(self.f.root.resolve())})
        previous = os.environ.get('STEPHEN_PROJECT_ROOTS')
        os.environ['STEPHEN_PROJECT_ROOTS'] = project_roots
        self.addCleanup(lambda: os.environ.pop('STEPHEN_PROJECT_ROOTS', None) if previous is None
                        else os.environ.__setitem__('STEPHEN_PROJECT_ROOTS', previous))
        self.service = CodexOrchestrationService(self.f.f.db_path, ControlledExecutor(), plan_bound=True)
        self.addCleanup(self.service.close)
        self.flow = DailyTaskFlow(self.db, self.user, self.session, self.service)

    def save_plan(self, status):
        data = json.dumps({'execution_context': {'kind': 'local_mock_plan', 'status': status, 'plan': self.plan}})
        self.db.execute("""INSERT INTO conversation_messages(channel,sender_ref,message_id,conversation_ref,
            body_hash,status,response_json,created_at) VALUES ('cli','sid',?,?,?,'completed',?,'now')""",
            (str(self.db.total_changes), self.session, 'hash', data))

    def count(self, table):
        return self.db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]

    def create(self):
        preview = self.flow.handle('创建任务并预览执行')
        self.assertIn('允许修改：app.py', preview)
        return re.search(r'确认执行 ([a-f0-9]{8})', preview)[1]

    def test_explicit_creation_binds_new_task_and_restores_pending_preview(self):
        initial = self.count('personal_goal_tasks')
        self.assertFalse(is_task_control('批准计划 1234abcd v1'))
        self.assertIsNone(self.flow.handle('普通问答'))
        self.assertEqual(initial, self.count('personal_goal_tasks'))
        code = self.create()
        self.assertEqual(initial + 1, self.count('personal_goal_tasks'))
        row = self.db.execute('SELECT * FROM daily_task_context').fetchone()
        self.assertNotEqual(self.f.f.task.task_id, row['task_id'])
        self.assertEqual(code, self.create())
        self.assertEqual(initial + 1, self.count('personal_goal_tasks'))
        with closing(connect(self.f.f.db_path)) as db:
            restored = DailyTaskFlow(db, self.user, self.session, self.service)
            self.assertIn(code, restored.handle('查看执行预览'))
            other = DailyTaskFlow(db, self.user, 'other-session', self.service)
            self.assertNotIn(code, other.handle('查看执行预览'))
            self.assertIn('没有已绑定', other.handle('确认执行 ' + code))
        self.assertIn('独立确认码', self.flow.handle('确认执行 bad'))
        self.assertIn('已取消本次', self.flow.handle('取消执行预览'))
        self.assertIn('失效', self.flow.handle('确认执行 ' + code))
        with patch('runtime.conversation.control_approval.uuid4', return_value=SimpleNamespace(hex=code)):
            self.assertIn('历史确认码冲突', self.flow.handle('创建任务并预览执行'))
        self.assertIn('失效', self.flow.handle('确认执行 ' + code))
        self.assertNotEqual(code, self.create())
        self.assertEqual(0, self.count('codex_executions'))

    def test_failed_or_unapproved_preview_leaves_no_new_task_or_handoff(self):
        before = [self.count(t) for t in ('personal_goal_tasks', 'agent_handoffs', 'daily_task_context')]
        self.save_plan('pending')
        self.assertIn('先批准', self.flow.handle('创建任务并预览执行'))
        self.plan['write_files'] = ['test_app.py']
        self.save_plan('approved')
        self.assertIn('超出已核准范围', self.flow.handle('创建任务并预览执行'))
        self.plan['write_files'] = ['app.py']
        self.save_plan('approved')
        (self.f.root / 'owner.txt').write_text('pending user changes')
        self.assertIn('clean authorized Git', self.flow.handle('创建任务并预览执行'))
        self.assertEqual(before, [self.count(t) for t in ('personal_goal_tasks', 'agent_handoffs', 'daily_task_context')])

    def test_scope_changes_after_preview_require_fresh_confirmation(self):
        code = self.create()
        self.scope = TaskScope(self.scope.goal_id, self.scope.base, self.scope.files, self.scope.tests, 60)
        self.assertIn('范围已变化', self.flow.handle('确认执行 ' + code))
        new_code = self.create()
        self.assertNotEqual(code, new_code)
        self.assertIn('独立确认码', self.flow.handle('确认执行 ' + code))
        self.assertEqual(0, self.count('codex_executions'))

    def test_concurrent_previews_share_one_task_and_approval(self):
        def preview(_):
            with closing(connect(self.f.f.db_path)) as db:
                return DailyTaskFlow(db, self.user, self.session, self.service).handle('创建任务并预览执行')
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(preview, [0, 1])
        self.assertIn('确认执行 ', first)
        self.assertEqual(first, second)
        self.assertEqual(1, self.count('daily_task_context'))
        self.assertEqual(0, self.count('codex_executions'))

    def test_confirm_once_and_review_from_restored_session(self):
        code = self.create()
        self.assertIn('执行状态', self.flow.handle('确认执行 ' + code))
        self.assertIn('执行状态', self.flow.handle('确认执行 ' + code))
        self.assertEqual(1, self.count('codex_executions'))
        self.wait_for_status('已返回')
        self.service.close()
        with closing(connect(self.f.f.db_path)) as reopened, CodexOrchestrationService(
                self.f.f.db_path, ControlledExecutor(), plan_bound=True) as service:
            flow = DailyTaskFlow(reopened, self.user, self.session, service)
            self.assertIn('已返回', flow.handle('确认执行 ' + code))
            self.assertIn('先在当前会话查看', flow.handle('确认验收当前任务'))
            self.assertIn('app.py', flow.handle('查看执行结果'))
            self.assertIn('已签收', flow.handle('确认验收当前任务'))
            status = reopened.execute("""
                SELECT t.status FROM daily_task_context c JOIN personal_goal_tasks t USING(task_id)
                WHERE c.user_ref=? AND c.session_id=?
            """, (self.user, self.session)).fetchone()[0]
            self.assertEqual('completed', status)
            self.assertEqual([], service.executor.calls)
        self.assertEqual(1, len(self.service.executor.calls))

    def wait_for_status(self, wanted):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            state = self.flow.handle('查看执行状态')
            if wanted in state:
                return
            time.sleep(.04)
        self.fail(f'expected {wanted}; last status: {state}')

    def test_stop_current_task_in_chat_and_observe_process_exit(self):
        self.service.executor.release.clear()
        code = self.create()
        self.assertIn('执行状态', self.flow.handle('确认执行 ' + code))
        self.assertTrue(self.service.executor.entered.wait(8))
        self.plan = {**self.plan, 'plan_id': 'abcd1234', 'request': '准备另一项改动'}
        self.save_plan('approved')
        self.assertIn('保留当前执行', self.flow.handle('创建任务并预览执行'))
        self.assertEqual(1, self.count('daily_task_context'))
        self.assertIn('已请求停止', self.flow.handle('停止当前任务'))
        self.wait_for_status('已核实停止')
        self.assertIn('已核实停止', self.flow.handle('确认执行 ' + code))
        self.assertNotIn('确认执行 ', self.flow.handle('重新预览执行'))
        self.assertEqual(1, self.count('codex_executions'))
        self.assertEqual(1, len(self.service.executor.calls))

    def test_unknown_execution_is_observed_without_replay_after_restart(self):
        self.service.executor.mode = 'crash'
        code = self.create()
        self.assertIn('执行状态', self.flow.handle('确认执行 ' + code))
        self.wait_for_status('状态未知')
        self.service.close()
        with closing(connect(self.f.f.db_path)) as reopened, CodexOrchestrationService(
                self.f.f.db_path, ControlledExecutor(), plan_bound=True) as service:
            flow = DailyTaskFlow(reopened, self.user, self.session, service)
            for text in ('查看执行状态', '确认执行 ' + code, '创建任务并预览执行'):
                self.assertIn('状态未知', flow.handle(text))
            self.assertNotIn('确认执行 ', flow.handle('重新预览执行'))
            self.assertEqual([], service.executor.calls)
        self.assertEqual(1, self.count('codex_executions'))

    def test_failed_execution_with_file_changes_cannot_be_retried(self):
        self.service.executor.mode = 'failure'
        code = self.create()
        self.flow.handle('确认执行 ' + code)
        self.wait_for_status('执行或独立测试失败')
        self.assertIn('没有文件改动', self.flow.handle('重新预览执行'))
        self.assertEqual(1, self.count('codex_executions'))

    def test_empty_failed_attempt_requires_separate_preview_and_confirmation(self):
        self.assertNotIn('确认执行 ', self.flow.handle('重新预览执行'))
        first_code = self.create()
        with patch.object(fixtures.MockExecutor, 'run', return_value=SimpleNamespace(returncode=1, reason=None)):
            self.flow.handle('确认执行 ' + first_code)
            self.wait_for_status('执行或独立测试失败')
        first = self.db.execute('SELECT * FROM codex_executions').fetchone()
        tasks = self.count('personal_goal_tasks')
        self.assertNotIn('确认执行 ', self.flow.handle('创建任务并预览执行'))
        self.assertIn('退出码：1', self.flow.handle('查看执行结果'))
        tree = Path(first['workspace'])
        baseline = tree.joinpath('app.py').read_bytes()
        tree.joinpath('app.py').write_text('owner change')
        self.assertIn('工作树已有改动', self.flow.handle('重新预览执行'))
        tree.joinpath('app.py').write_bytes(baseline)
        diff = self.f.f.db_path.parent / 'codex-deliveries' / first['handoff_id'] / 'diff.patch'
        diff.write_bytes(b'changed evidence')
        self.assertNotIn('确认执行 ', self.flow.handle('重新预览执行'))
        diff.write_bytes(b'')
        preview = self.flow.handle('重新预览执行')
        self.assertIn('允许修改：app.py', preview)
        code = re.search(r'确认执行 ([a-f0-9]{8})', preview)[1]
        self.assertNotEqual(first_code, code)
        self.assertEqual(preview, self.flow.handle('重新预览执行'))
        self.assertIn('已取消', self.flow.handle('取消执行预览'))
        before = self.count('agent_handoffs')
        for used in (first_code, code):
            with patch('runtime.conversation.control_approval.uuid4', return_value=SimpleNamespace(hex=used)):
                self.assertIn('历史确认码冲突', self.flow.handle('重新预览执行'))
        self.assertEqual(before, self.count('agent_handoffs'))
        self.assertIn('失效', self.flow.handle('确认执行 ' + code))
        preview = self.flow.handle('重新预览执行')
        code = re.search(r'确认执行 ([a-f0-9]{8})', preview)[1]
        self.assertIn('失败', self.flow.handle('确认执行 ' + first_code))
        self.assertEqual(1, self.count('codex_executions'))
        tree.joinpath('late.txt').write_text('unreviewed')
        self.assertIn('工作树已有改动', self.flow.handle('确认执行 ' + code))
        self.assertEqual(1, self.count('codex_executions'))
        tree.joinpath('late.txt').unlink()
        self.service.close()
        with CodexOrchestrationService(self.f.f.db_path, ControlledExecutor(), plan_bound=True) as service:
            restored = DailyTaskFlow(self.db, self.user, self.session, service)
            self.assertEqual(preview, restored.handle('查看执行预览'))
            self.assertIn('执行状态', restored.handle('确认执行 ' + code))
            self.assertIn('执行状态', restored.handle('确认执行 ' + code))
            self.assertIn('失败', restored.handle('确认执行 ' + first_code))
            self.flow = restored
            self.wait_for_status('已返回')
            self.assertIn('app.py', restored.handle('查看执行结果'))
            self.assertIn('已签收', restored.handle('确认验收当前任务'))
            self.assertNotIn('确认执行 ', restored.handle('重新预览执行'))
        self.assertEqual(tasks, self.count('personal_goal_tasks'))
        records = self.db.execute('SELECT handoff_id,workspace,status FROM codex_executions ORDER BY rowid').fetchall()
        self.assertEqual(['failed', 'returned'], [r['status'] for r in records])
        self.assertNotEqual(records[0]['handoff_id'], records[1]['handoff_id'])
        self.assertNotEqual(records[0]['workspace'], records[1]['workspace'])
        self.assertEqual(baseline, tree.joinpath('app.py').read_bytes())
