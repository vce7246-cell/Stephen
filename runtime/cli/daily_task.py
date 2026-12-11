"""Single-task controls for one authenticated daily conversation."""

import hmac
import json
import re
import sqlite3
import subprocess

from runtime.cli.task_review import accept_result, render_result
from runtime.cli.task_scope import load_task_scope
from runtime.conversation.control_approval import ControlApproval, PLAN_EXECUTION_PREFIX
from runtime.conversation.plan_preview import PlanPreview
from runtime.database.repositories import transaction
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.router.task_execution import CodexTaskExecution, execution_label, plan_claim_key
from runtime.scope.files import ProjectFileService
from runtime.scope.store import ScopeStore


_CREATE = '创建任务并预览执行'
_RETRY = '重新预览执行'
_PREVIEW = {'查看当前执行审批', '查看执行预览'}
_STATUS = {'查看执行状态', '查看当前任务状态', '当前任务怎么样了'}
_STOP = {'停止当前执行', '停止当前任务'}
_CANCEL = {'取消执行预览', '取消本次执行', '拒绝执行'}
_RESULT = {'查看执行结果', '执行结果', '看看执行结果'}
_ACCEPT = '确认验收当前任务'
_ACTIONS = {_CREATE, _RETRY, _ACCEPT} | _PREVIEW | _STATUS | _STOP | _RESULT | _CANCEL
_PHASE = {'starting': '准备启动', 'running': '正在执行', 'verifying': '正在独立验证',
          'returned': '已返回，可查看执行结果',
          'failed': '执行或独立测试失败。请先输入“查看执行结果”。若核实没有改动，可输入“重新预览执行”。',
          'timeout': '超时', 'cancelled': '已核实停止', 'unknown': '状态未知，不能自动重放'}


def is_task_control(text):
    text = text.strip()
    return text in _ACTIONS or text.startswith('确认执行')


def requires_new_task_authority(text):
    text = text.strip()
    return text in {_CREATE, _RETRY} or text.startswith('确认执行')


class DailyTaskFlow:
    def __init__(self, db, user, session_id, service):
        self.db, self.user, self.session, self.service = db, user, session_id, service
        self.scopes = ScopeStore(db)

    def handle(self, text):
        self.submitted_execution = None
        text = text.strip()
        if not is_task_control(text):
            return None
        try:
            project = self.scopes.current(self.user)
            if not project:
                raise ValueError('请先进入本任务所属的项目。')
            if text in {_CREATE, _RETRY}:
                try:
                    return self._create(project, retry=text == _RETRY)
                except sqlite3.OperationalError as exc:
                    # A concurrent preview may still be validating its Git worktree.
                    # Re-read the committed binding after SQLite's first busy timeout.
                    if getattr(exc, 'sqlite_errorcode', None) != sqlite3.SQLITE_BUSY:
                        raise
                    return self._create(project, retry=text == _RETRY)
            # This row is selected only by an explicit create/preview in this exact
            # conversation and project, never by the most recent project-wide Task.
            row = self._current(project)
            if row is None:
                raise ValueError('本会话在当前项目没有已绑定的执行任务。')
            executed = self._execution(row, code=row['approval_code'])
            if text.startswith('确认执行'):
                match = re.fullmatch(r'确认执行\s+([0-9a-fA-F]{8})', text)
                if not match:
                    raise ValueError('请使用本次执行预览的独立确认码。')
                if not hmac.compare_digest(match[1].lower(), row['approval_code']):
                    previous = self._execution(row, code=match[1].lower())
                    if previous:
                        return self._status(previous)
                    raise ValueError('请使用本次执行预览的独立确认码。')
                if executed:
                    return self._status(executed)
                # submit() rechecks the execution model before consuming the code.
                self._check_preview(project, row, verify_executor=False)
                state = self.service.submit(self.user, self.session, row['approval_code'])
                self.submitted_execution = state['execution_id']
                return self._show_status(state)
            if text in _PREVIEW:
                if executed:
                    return self._status(executed)
                return self._show_preview(*self._check_preview(project, row))
            if text in _CANCEL:
                if executed:
                    return '本次任务已有执行记录。可查看执行状态，运行中可输入“停止当前执行”。'
                with transaction(self.db):
                    updated = self.db.execute("""
                        UPDATE natural_control_approvals SET status='expired'
                        WHERE session_id=? AND user_ref=? AND project_id=? AND approval_code=?
                          AND status='pending' AND command LIKE ?
                    """, (self.session, self.user, project.project_id, row['approval_code'], PLAN_EXECUTION_PREFIX + '%'))
                return '已取消本次执行预览。' if updated.rowcount else '本次执行预览已失效。'
            if not executed and text in _RESULT:
                executed = self._execution(row)
            if not executed:
                return '任务已创建，尚未启动执行。可输入“查看执行预览”核对独立确认。'
            if text in _RESULT:
                return render_result(self.db, self.user, self.session, self.service, executed)
            if text == _ACCEPT:
                return accept_result(self.db, self.user, self.session, self.service, executed)
            return self._status(executed, stop=text in _STOP)
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            return f'Task 请求未完成：{exc}'

    def _approved(self, project):
        saved = PlanPreview.stored(self.db, self.session, self.user, project.project_id)
        if not saved or saved['status'] != 'approved':
            raise ValueError('请先批准本会话、当前项目的开发计划。')
        return saved['plan']

    def _current(self, project):
        return self.db.execute("""
            SELECT d.*, t.status AS task_status FROM daily_task_context d
            JOIN personal_goal_tasks t ON t.task_id=d.task_id AND t.user_ref=d.user_ref
            WHERE d.user_ref=? AND d.session_id=? AND d.project_id=?
            ORDER BY d.rowid DESC LIMIT 1
        """, (self.user, self.session, project.project_id)).fetchone()

    def _scope(self, project, plan):
        root, _ = ProjectFileService(self.scopes)._root(self.user, project.project_id)
        scope = load_task_scope(project.project_id, root)
        files = plan.get('write_files')
        if files is None:
            # Older sample plans sometimes recorded a plain list. Prose with file
            # descriptions is ambiguous and requires a fresh structured preview.
            files = plan['sections']['拟修改文件'].split(', ')
        if (not isinstance(files, list) or not files or any(name not in scope.files for name in files)
                or len(set(files)) != len(files)):
            raise ValueError('计划的拟修改文件超出已核准范围或无法精确辨认，请核对并重新预览计划。')
        return root, scope, sorted(files)

    def _execution(self, row, *, code=None):
        key = plan_claim_key(self.user, self.session, {'approved_plan': row['approved_plan']})
        prefix = self.service._key(self.user, self.session, code) + '-' if code else ''
        found = self.db.execute("""
            SELECT e.execution_id FROM codex_executions e JOIN agent_handoffs h USING(handoff_id)
            WHERE e.user_ref=? AND e.project_id=? AND h.task_id=? AND e.request_id LIKE ?
            ORDER BY e.rowid DESC LIMIT 1
        """, (self.user, row['project_id'], row['task_id'], prefix + '%-p' + key)).fetchone()
        return found[0] if found else None

    def _check_preview(self, project, row, *, verify_executor=True):
        plan = self._approved(project)
        if PlanPreview.command(plan) != row['approved_plan']:
            raise ValueError('已批准计划已变化，请重新预览。')
        root, scope, files = self._scope(project, plan)
        command, data = self._pending_command(project, row, root, scope, files)
        if verify_executor:
            CodexTaskExecution(self.db, self.service.executor).check_executor(data)
        label = execution_label(self.db, self.user, command, getattr(self.service.executor, 'executor_name', 'codex'))
        return label, row['approval_code']

    def _pending_command(self, project, row, root, scope, files):
        pending = self.db.execute("""
            SELECT command FROM natural_control_approvals
            WHERE user_ref=? AND session_id=? AND project_id=? AND status='pending' AND approval_code=?
        """, (self.user, self.session, project.project_id, row['approval_code'])).fetchone()
        approvals = ControlApproval(self.db)
        if (not pending or not pending[0].startswith(PLAN_EXECUTION_PREFIX)
                or not approvals.pending(self.session, self.user, pending[0], project.project_id)):
            raise ValueError('执行预览已失效，请重新输入“创建任务并预览执行”。')
        data = json.loads(pending[0][len(PLAN_EXECUTION_PREFIX):])
        if (data['approved_plan'] != row['approved_plan'] or data['task_id'] != row['task_id']
                or data['goal_id'] != scope.goal_id or data['base'] != scope.base or data['repo'] != str(root)
                or data['files'] != files or data['tests'] != list(scope.tests) or data['timeout'] != scope.timeout):
            raise ValueError('项目执行范围已变化，请重新预览。')
        if 'retry_of' in data:
            self.service.check_retry(self.db, self.user, self.session, data)
        return pending[0], data

    @staticmethod
    def _show_preview(label, code):
        return f'{label}\n仅预览；执行需输入“确认执行 {code}”，也可输入“取消执行预览”。'

    @staticmethod
    def _show_status(state):
        return '执行状态：' + _PHASE.get(state['phase'], '状态未知，不能自动重放')

    def _status(self, execution, *, stop=False):
        action = self.service.stop if stop else self.service.get_status
        state = action(self.user, self.session, execution)
        prefix = '已请求停止，需核实实际进程状态。\n' if stop and state.get('stop_requested') else ''
        return prefix + self._show_status(state)

    def _create(self, project, *, retry=False):
        with transaction(self.db):
            plan = self._approved(project)
            approved = PlanPreview.command(plan)
            key = (self.user, self.session, project.project_id, approved)
            row = self.db.execute("""
                SELECT * FROM daily_task_context WHERE user_ref=? AND session_id=? AND project_id=? AND approved_plan=?
            """, key).fetchone()
            previous = self._execution(row) if row else None
            if retry and not previous:
                raise ValueError('只有本会话已失败的执行才能重新预览。')
            if previous and not retry and self._execution(row, code=row['approval_code']):
                return self._status(previous)
            current = self._current(project)
            if current and current['approved_plan'] != approved and current['task_status'] != 'completed':
                prior = self._execution(current)
                if prior:
                    state = self.service.get_status(self.user, self.session, prior)
                    if state['phase'] not in {'failed', 'cancelled', 'timeout'}:
                        return (self._show_status(state) + '。本会话保留当前执行。'
                                '可查看执行结果，运行时可停止当前任务；核对并签收后再开始下一项。')
            root, scope, files = self._scope(project, plan)
            if row:
                task_id = row['task_id']
                try:
                    return self._show_preview(*self._check_preview(project, row))
                except ValueError:
                    pass  # Re-preview with the same Task and the current reviewed scope.
                if previous and not retry:
                    return self._status(previous)
            else:
                tasks = GoalTaskStore(self.db, GoalStore(self.db, project.project_id))
                task = tasks.create(self.user, scope.goal_id[:8], plan['request'], plan['sections']['验收标准'])
                if task is None or task.goal_id != scope.goal_id:
                    raise ValueError('当前项目缺少指定的已确认 Goal，无法创建任务。')
                task_id = task.task_id
            name = 'stephen-worktree-' + task_id
            if retry:
                name += '-' + previous
            target = self.service.path.parent / name
            proposal = CodexTaskExecution(self.db, self.service.executor, check_retry=self.service.check_retry).preview(
                self.user, self.session, task_id, root, target, files=files, tests=scope.tests,
                timeout=scope.timeout, plan_ref=approved, retry_of=previous if retry else None)
            if row and (proposal['code'] == row['approval_code'] or self._execution(row, code=proposal['code'])):
                raise ValueError('本次确认码与历史确认码冲突，请重新预览。')
            self.db.execute("""
                INSERT INTO daily_task_context(user_ref,session_id,project_id,approved_plan,task_id,approval_code)
                VALUES (?,?,?,?,?,?) ON CONFLICT(user_ref,session_id,project_id,approved_plan)
                DO UPDATE SET approval_code=excluded.approval_code
            """, (*key, task_id, proposal['code']))
            row = self.db.execute('SELECT * FROM daily_task_context WHERE task_id=?', (task_id,)).fetchone()
            # preview() already checked the source tree and produced this label.
            # Verify its stored binding against the owner scope before committing.
            self._pending_command(project, row, root, scope, files)
            return self._show_preview(proposal['text'], proposal['code'])
