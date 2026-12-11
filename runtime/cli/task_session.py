"""Explicit, model-free execution controls for the authenticated CLI session."""
import json
import re
import subprocess

from runtime.cli.mock_runtime import LocalMockExecutor
from runtime.router.orchestration import CodexOrchestrationService
from runtime.router.task_execution import (ClaudeCodeFakeExecutor, ClaudeCodeProcessExecutor,
                                           CodexProcessExecutor, CodexTaskExecution)
from runtime.scope.files import ProjectFileService
from runtime.scope.store import ScopeStore


_PREVIEW = re.compile(
    r'/task preview ([0-9a-f]{8} v[1-9][0-9]*) ([0-9a-f]{32}) "([^"\r\n]+)" (\S+) (\S+) ([0-9]{1,4})')
_HELP = ('/task preview PLAN_ID vVERSION TASK_ID "绝对工作树路径" 文件[,文件] unittest模块[,模块] 秒数\n'
         '/task confirm 确认码 | /task status 执行ID | /task result 执行ID\n'
         '执行期间保持 CLI 打开；退出会请求停止。')


def run_task_session(path, db, user, sender, *, mock, executor_name=None, read_line=None, write=None, report=None):
    read_line, write = read_line or input, write or print
    row = db.execute("SELECT harness_session_ref FROM conversation_sessions WHERE channel='cli' "
                     "AND sender_ref=? AND conversation_ref=? AND user_ref=?", (sender, sender, user)).fetchone()
    if not row:
        raise ValueError('需要同一 Windows 绑定下已有的 Stephen CLI 会话。')
    session = row['harness_session_ref']
    scope = ScopeStore(db)
    if executor_name == 'claude-code':
        executor = ClaudeCodeFakeExecutor() if mock else ClaudeCodeProcessExecutor()
    else:
        executor = LocalMockExecutor() if mock else CodexProcessExecutor()
    tasks = CodexTaskExecution(db, executor)
    write('Stephen | 单 Task 执行' + (' | LOCAL MOCK' if mock else '') + ' | 不派发 Planner 或 Answer。')
    write(_HELP)
    with CodexOrchestrationService(path, executor, plan_bound=True) as service:
        while True:
            try:
                text = read_line().strip()
            except (EOFError, StopIteration, KeyboardInterrupt):
                return
            if not text:
                continue
            try:
                preview = _PREVIEW.fullmatch(text)
                action = re.fullmatch(r'/task (confirm|status|result) ([0-9a-f]{8}|[0-9a-f]{32})', text)
                if preview:
                    plan, task, worktree, files, tests, timeout = preview.groups()
                    project = scope.current(user)
                    if not project:
                        raise ValueError('当前项目不可用。')
                    root, _ = ProjectFileService(scope)._root(user, project.project_id)
                    proposal = tasks.preview(user, session, task, root, worktree, files=files.split(','),
                                             tests=tests.split(','), timeout=int(timeout), plan_ref=plan)
                    write(proposal['text'] + '\n仅预览；执行需输入 /task confirm ' + proposal['code'])
                    if report is not None:
                        report('Task：等待独立确认')
                    continue
                if not action or (action[1] == 'confirm') != (len(action[2]) == 8):
                    write(_HELP)
                    continue
                verb, key = action.groups()
                if verb == 'confirm':
                    payload = service.submit(user, session, key)
                elif verb == 'status':
                    payload = service.get_status(user, session, key)
                else:
                    result = service.collect_result(user, session, key)
                    if result is None:
                        write('Task 尚未结束；可查询状态。')
                        continue
                    payload = {name: result[name] for name in ('status', 'exit_code', 'review', 'files',
                               'tests', 'diff_path', 'stdout_path', 'stderr_path', 'billing', 'evidence_id')}
                write(json.dumps(payload, ensure_ascii=False, sort_keys=True))
                if report is not None:
                    report('Task：' + (payload['status'] if verb == 'result' else payload['phase']))
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                write(f'Task 请求未完成：{exc}')
                if report is not None:
                    report('Task：请求未完成')
