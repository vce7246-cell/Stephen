"""Session-approved single Task orchestration over the existing Codex executor."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import traceback
from types import SimpleNamespace
from uuid import uuid4

from runtime.cli.state import control_revision
from runtime.conversation.control_approval import ControlApproval, PLAN_EXECUTION_PREFIX
from runtime.core.goal_deadlines import deadline_state
from runtime.database.repositories import transaction
from runtime.router import codex_cli
from runtime.router.artifacts import AgentArtifactStore
from runtime.router.codex_models import resolve_execution_model
from runtime.router.service import AgentRouter

PREFIX = '执行Codex任务：'
CLAUDE_PREFIX = '执行ClaudeCode任务：'


def _json(value): return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def execution_command(data):
    prefix = CLAUDE_PREFIX if data.get('executor_key', '').endswith('claude_code') else PREFIX
    return (PLAN_EXECUTION_PREFIX if 'approved_plan' in data else prefix)+_json(data)


def plan_claim_key(user, session, data):
    return hashlib.sha256(_json([user, session, data['approved_plan']]).encode()).hexdigest()[:24]


def require_approved_plan(db, user, session, reference):
    from runtime.conversation.plan_preview import PlanPreview
    from runtime.scope.store import ScopeStore
    project = ScopeStore(db).current(user)
    saved = PlanPreview.stored(db, session, user, project.project_id) if project else None
    if saved and saved['status'] == 'approved':
        plan = saved['plan']
        if reference in (PlanPreview.command(plan), f"{plan['plan_id']} v{plan['version']}"):
            return plan, PlanPreview.command(plan)
    raise ValueError('需要同一会话、用户和项目中已批准的当前计划及准确版本。')


def _git(root, *args, ok=(0,)):
    result = subprocess.run(['git', '--no-pager', '-C', str(root), '-c', 'core.hooksPath=/dev/null',
                             '-c', 'core.fsmonitor=false', *args],
                            capture_output=True, timeout=30, check=False)
    if result.returncode not in ok: raise ValueError('Git operation failed; inspect retained workspace')
    return result.stdout


def _relative(value):
    if (not isinstance(value, str) or not value or '\\' in value or ':' in value
            or any(p in ('', '.', '..') or p.lower() == '.git' for p in value.split('/'))
            or Path(value).is_absolute()):
        raise ValueError('explicit relative file paths required')
    return value


def _source_hash(root):
    digest = hashlib.sha256(_git(root, 'rev-parse', 'HEAD'))
    digest.update(_git(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all'))
    digest.update(_git(root, 'diff', '--no-ext-diff', '--no-textconv', '--binary', 'HEAD'))
    for raw in sorted(_git(root, 'ls-files', '-z', '--others', '--exclude-standard').split(b'\0')):
        if not raw: continue
        name = raw.decode('utf-8'); path = root/_relative(name)
        if codex_cli._redirected(path): raise ValueError('redirected source file')
        digest.update(raw)
        with path.open('rb') as f:
            for chunk in iter(lambda: f.read(1024*1024), b''): digest.update(chunk)
    return digest.hexdigest()


def _check_filters(root):
    # Do this before status/diff: clean filters can execute while comparing files.
    tracked = [x for x in _git(root,'ls-tree','-r','--name-only','-z','HEAD').decode().split('\0') if x]
    if tracked:
        attributes = _git(root,'check-attr','--cached','-z','filter','--',*tracked).split(b'\0')
        if any(value not in (b'unspecified',b'unset') for value in attributes[2::3]):
            raise ValueError('checkout filters require separate review')
        for name in tracked:
            if Path(name).name=='.gitattributes' and re.search(rb'(?m)^[^#\n]*\bfilter\b',_git(root,'show','HEAD:'+name)):
                raise ValueError('committed checkout filters require separate review')


def _validate(db, user, data, *, source=True, executor_name='codex'):
    fields = {'task_id','goal_id','goal_revision','task_updated_at','handoff_id','repo','executor_key',
              'worktree','base','source_hash','files','tests','timeout'}
    if isinstance(data, dict) and str(data.get('executor_key', '')).startswith('codex-process:'):
        fields.add('execution_model')
        model = data.get('execution_model')
        if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', model):
            raise ValueError('本次预览缺少有效的 Codex 执行模型，请重新创建执行预览。')
    if not isinstance(data, dict) or set(data) not in (fields, fields | {'approved_plan'}, fields | {'approved_plan', 'retry_of'}):
        raise ValueError('invalid execution proposal')
    if 'retry_of' in data and not re.fullmatch('[0-9a-f]{32}', str(data['retry_of'])):
        raise ValueError('invalid previous execution')
    if (any(not isinstance(data[k],str) or not re.fullmatch('[0-9a-f]{32}',data[k]) for k in ('task_id','goal_id','handoff_id'))
            or any(not isinstance(data[k],str) for k in ('repo','worktree','base','source_hash','task_updated_at','executor_key'))):
        raise ValueError('invalid execution binding')
    router = AgentRouter(db)
    owned_goal=db.execute('SELECT project_id FROM personal_goals WHERE goal_id=? AND user_ref=?',
                         (data['goal_id'],user)).fetchone()
    resolved = router._task(user, owned_goal[0], data['task_id'][:8]) if owned_goal else None
    if not resolved: raise ValueError('Task, Goal, project or dependencies unavailable')
    task, goal, project = resolved
    if project.status != 'active' or project.sensitivity != 'standard':
        raise ValueError('active nonsensitive project required')
    if (task['task_id'] != data['task_id'] or goal['goal_id'] != data['goal_id']
            or goal['revision'] != data['goal_revision'] or task['updated_at'] != data['task_updated_at']
            or deadline_state(goal['deadline_note'], datetime.now(timezone.utc)) not in ('future','unlimited')):
        raise ValueError('Task version or Goal deadline changed')
    handoff = router.detail(user, project.project_id, data['handoff_id'][:8])
    if (not handoff or handoff['handoff_id'] != data['handoff_id'] or handoff['task_id'] != task['task_id']
            or handoff['executor'] != executor_name or handoff['status'] not in ('pending','ready')
            or handoff['task_title'] != task['title'] or handoff['task_criteria'] != task['success_criteria']
            or handoff['task_updated_at'] != task['updated_at'] or handoff['task_status'] != task['status']
            or handoff['goal_revision'] != goal['revision'] or handoff['goal_title'] != goal['title']
            or handoff['goal_criteria'] != goal['success_criteria'] or handoff['goal_deadline'] != goal['deadline_note']):
        raise ValueError('handoff unavailable or changed')
    if (not isinstance(data['files'], list) or not data['files'] or any(not isinstance(x,str) for x in data['files'])
            or len(set(data['files'])) != len(data['files'])
            or not isinstance(data['tests'], list) or not data['tests']
            or any(not isinstance(x,str) or not re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*', x) for x in data['tests'])
            or type(data['timeout']) is not int or not 1 <= data['timeout'] <= 1800):
        raise ValueError('explicit file scope, unittest selectors and bounded timeout required')
    for name in data['files']: _relative(name)
    root = codex_cli._workspace(data['repo']); target = Path(data['worktree'])
    if 'approved_plan' in data:
        from runtime.scope.files import ProjectFileService
        mapped, _ = ProjectFileService(router.scopes)._root(user, project.project_id)
        if root != mapped:
            raise ValueError('execution source must match the authorized project root')
        if source:
            _check_filters(root)
            if _git(root, 'status', '--porcelain=v1', '--untracked-files=all'):
                raise ValueError('clean authorized Git project required for approved-plan execution')
    db_file = db.execute('PRAGMA database_list').fetchone()['file']
    if not db_file or Path(db_file).resolve().parent.is_relative_to(root):
        raise ValueError('runtime database and receipts must be outside original repository')
    if (not target.is_absolute() or not target.parent.is_dir() or codex_cli._redirected(target.parent)
            or target.resolve().is_relative_to(root) or root.is_relative_to(target.resolve())):
        raise ValueError('new isolated worktree outside source required')
    if source:
        if target.exists(): raise ValueError('worktree already exists; never replay')
        _check_filters(root)
        if _git(root, 'rev-parse', 'HEAD').decode().strip() != data['base'] or _source_hash(root) != data['source_hash']:
            raise ValueError('source changed; preview again')
    return task, goal, project, handoff


def execution_label(db, user, command, executor_name='codex'):
    data = json.loads(command.split('：', 1)[1])
    task, goal, project, _ = _validate(db, user, data, executor_name=executor_name)
    plan = data.get('approved_plan')
    plan_label = f"已批准计划：{plan.split(':')[1]} v{plan.split(':')[2]}\n" if plan else ''
    if 'retry_of' in data:
        plan_label += f"重新预览执行：上次失败记录 {data['retry_of'][:8]}；本次使用新的工作树和确认码。\n"
    process = (f"执行器：npm Codex {CodexProcessExecutor.version}；执行模型：{data['execution_model']}；node_repl 禁用。\n"
               "工具网络关闭不等于 Loopback 完全隔离；独立 unittest 使用宿主权限。\n"
               if data['executor_key'].startswith('codex-process:') else '')
    display_name = 'Claude Code' if executor_name == 'claude_code' else 'Codex'
    if executor_name == 'claude_code':
        process = (f"执行器：Claude Code {ClaudeCodeProcessExecutor.version}（VSCode）。\n"
                   if data['executor_key'].startswith('vscode:') else "执行器：Claude Code（LOCAL MOCK）。\n")
    permissions = 'bypassPermissions；工具 Read、Edit' if executor_name == 'claude_code' else 'workspace-write'
    return (process+plan_label+f"项目：{project.name}\n任务：{task['title']}\n范围与验收：{task['success_criteria']}\n"
            f"原目录：{data['repo']}（保留现有修改）\n隔离工作目录：{data['worktree']}\n"
            f"基线 Commit：{data['base']}（不复制原目录未提交内容）\n"
            f"允许修改：{'、'.join(data['files'])}\n独立验证：Python 标准库 unittest {' '.join(data['tests'])}\n"
            f"{display_name} 权限：{permissions}；最长 {data['timeout']} 秒；最多一次启动，不自动重试。\n"
            f"{display_name} 使用自己的模型账号及费用体系，费用 UNKNOWN，不受 Stephen Provider 预算约束。"
            "确认仅授权这次执行；结果和测试仍需人工验收，不自动完成 Task 或 Goal。"
            f"{20 if executor_name == 'claude_code' else 10} 分钟内在本会话确认，也可取消。")


class CodexProcessExecutor:
    executable = str(Path.home()/'AppData/Roaming/npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe')
    expected_sha256 = '2692c8c7bb2cf8b0aefe638741fc90236f4b824c59578ce84994f9de58200993'
    version = '0.163.0'
    desktop_markers = ('CODEX_WINDOWS_REGISTERED_CORE','CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY',
                       'CODEX_APP_RUNTIME_CLI_PATH','CODEX_THREAD_ID','CODEX_SESSION_ID','CODEX_APP_TOOLS_PIPE_PATH')

    def __init__(self, model=None):
        self.model = model

    def resolve_model(self):
        path, _ = self._reviewed_binary()
        return resolve_execution_model(str(path), self.model, version=self.version)

    @staticmethod
    def _windows_identity():
        import ctypes
        if os.name != 'nt': raise ValueError('reviewed Windows CLI required')
        return dict(sid=codex_cli.windows_sid(),is_admin=bool(ctypes.windll.shell32.IsUserAnAdmin()))

    def _environment(self, env):
        if any(env.get(key) for key in self.desktop_markers):
            raise ValueError('Desktop environment is not a verified ordinary terminal; no variables were cleared')
        identity = self._windows_identity()
        if identity['is_admin']: raise ValueError('administrator launch is not authorized')
        return dict(windows_identity=identity,terminal_origin='not independently verified',
                    environment_markers={key:bool(env.get(key)) for key in self.desktop_markers})

    def _reviewed_binary(self):
        path = Path(self.executable)
        if not path.is_file() or codex_cli._redirected(path): raise ValueError('reviewed CLI file unavailable')
        digest = AgentArtifactStore._hash(path)
        if digest != self.expected_sha256: raise ValueError('reviewed CLI digest changed')
        return path, digest

    def preflight(self):
        receipt = self._environment(os.environ)
        path, digest = self._reviewed_binary()
        version = subprocess.run([str(path),'--version'],capture_output=True,text=True,encoding='utf-8',timeout=10,check=False)
        if version.returncode or version.stdout.strip() != 'codex-cli '+self.version:
            raise ValueError('reviewed CLI version changed')
        return dict(receipt,executable=str(path),sha256=digest,version=self.version)

    def run(self, argv, prompt, *, stdout, stderr, **context):
        receipt = self.preflight()
        if (argv[0] != self.executable or '--sandbox' not in argv or '--cd' not in argv
                or argv[argv.index('--sandbox')+1] != 'workspace-write'):
            raise ValueError('reviewed CLI, workspace-write and explicit working directory required')
        if argv.count('--model') != 1 or argv.index('--model') < argv.index('exec'):
            raise ValueError('需要预览中已确认的 Codex 执行模型。')
        model = argv[argv.index('--model') + 1]
        argv = [argv[0],'-c','mcp_servers.node_repl.enabled=false',*argv[1:]]
        def observe(actual_argv, env):
            record = dict(receipt,**self._environment(env),argv=list(actual_argv),execution_model=model,
                phase='before_popen',
                recorded_at=datetime.now(timezone.utc).isoformat(),
                user_ref=context['user_ref'],project_id=context['project_id'],handoff_id=context['handoff_id'],
                timeout=context['timeout'],loopback_isolation='UNVERIFIED',
                runtime_unittest_boundary='host process; outside Codex sandbox')
            with (Path(stdout.name).parent/'launch-context.json').open('x',encoding='utf-8') as file:
                file.write(_json(record))
        outcome = {}
        code = codex_cli._run_monitored(argv, prompt, context['db_file'], context['user_ref'],
            context['project_id'], context['handoff_id'], stdout=stdout, stderr=stderr,
            timeout=context['timeout'], outcome=outcome, active=context['active'],launch_observer=observe,
            process_observer=context.get('on_process'))
        return SimpleNamespace(returncode=code, reason=outcome.get('reason'))


class ClaudeCodeFakeExecutor:
    """Offline-only seam; never launches Claude Code or a child process."""
    is_mock = True
    executable = 'synthetic-claude-code'
    executor_name = 'claude_code'

    def __init__(self, mode='success'):
        self.mode, self.calls = mode, []

    def run(self, argv, prompt, *, stdout, stderr, **context):
        self.calls.append((list(argv), prompt, context))
        if self.mode == 'unknown':
            return SimpleNamespace(returncode=None, reason='unknown')
        if self.mode == 'failure':
            return SimpleNamespace(returncode=1, reason='process_failed')
        root = Path(argv[argv.index('--cd') + 1])
        target = root / context.get('fake_target', 'app.py')
        target.write_text(target.read_text(encoding='utf-8') + '\n# synthetic Claude Code change\n', encoding='utf-8')
        stdout.write('Synthetic Claude Code result; requires independent verification.\n')
        Path(argv[argv.index('--output-last-message') + 1]).write_text(
            'Synthetic Claude Code result; requires independent verification.', encoding='utf-8')
        return SimpleNamespace(returncode=0, reason=None)


class ClaudeCodeProcessExecutor:
    """Reviewed Claude Code CLI adapter; execution remains one-shot and task-bound."""
    executor_name = 'claude_code'
    version = '2.1.331'
    executable = str(Path.home() / '.vscode' / 'extensions' /
                     f'anthropic.claude-code-{version}-win32-x64' / 'resources' /
                     'native-binary' / 'claude.exe')
    expected_sha256 = 'db6a1c2506ce797e842028fb75f38f023a712ccbf9322497652510f0a179c806'

    def preflight(self):
        if os.name != 'nt':
            raise ValueError('reviewed Windows CLI required')
        if (os.environ.get('CLAUDECODE') or os.environ.get('CLAUDE_CODE_ENTRYPOINT')):
            raise ValueError('nested Claude Code session is not an approved terminal')
        executable = self.executable
        with open(executable, 'rb') as binary:
            if hashlib.file_digest(binary, 'sha256').hexdigest() != self.expected_sha256:
                raise ValueError('reviewed Claude Code binary changed')
        version = subprocess.run([executable, '--version'], capture_output=True,
                                 text=True, encoding='utf-8', timeout=10, check=False)
        if version.returncode or not version.stdout.strip().startswith(self.version + ' '):
            raise ValueError('reviewed Claude Code version changed')
        auth = subprocess.run([executable, 'auth', 'status'], capture_output=True,
                               text=True, encoding='utf-8', timeout=10, check=False)
        if auth.returncode or '"loggedIn": true' not in auth.stdout:
            raise ValueError('Claude Code login is unavailable')
        return {'version': self.version, 'auth': 'logged_in'}

    def run(self, argv, prompt, *, stdout, stderr, timeout, **context):
        self.preflight()
        worktree = argv[argv.index('--cd') + 1]
        command = [self.executable, '--print', '--input-format', 'text',
                   '--output-format', 'text', '--permission-mode', 'bypassPermissions',
                   '--tools', 'Read,Edit',
                   '--add-dir', worktree]
        if context.get('on_process') is not None:
            outcome = {}
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                code = codex_cli._run_monitored(
                    command, prompt, context['db_file'], context['user_ref'], context['project_id'],
                    context['handoff_id'], stdout=out, stderr=err, timeout=timeout, outcome=outcome,
                    active=context['active'], process_observer=context['on_process'], cwd=worktree,
                    executor=self.executor_name)
                if code is None:
                    reason = outcome.get('reason', 'unknown')
                    stderr.write(f'{reason} stdout_bytes={out.tell()} stderr_bytes={err.tell()}\n')
                    return SimpleNamespace(returncode=None, reason=reason)
                out.seek(0)
                err.seek(0)
                output = out.read().decode('utf-8', errors='replace')
                stdout.write(output)
                stderr.write(err.read().decode('utf-8', errors='replace'))
                Path(argv[argv.index('--output-last-message') + 1]).write_text(output, encoding='utf-8')
                return SimpleNamespace(returncode=code, reason=None if code == 0 else 'process_failed')
        try:
            result = subprocess.run(command, cwd=worktree, input=prompt, text=True,
                                    encoding='utf-8', stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            stdout_bytes = len(exc.stdout or b'')
            stderr_bytes = len(exc.stderr or b'')
            stderr.write(f'timeout stdout_bytes={stdout_bytes} stderr_bytes={stderr_bytes}\n')
            return SimpleNamespace(returncode=None,
                                   reason=f'timeout stdout_bytes={stdout_bytes} stderr_bytes={stderr_bytes}')
        stdout.write(result.stdout or '')
        stderr.write(result.stderr or '')
        report = argv[argv.index('--output-last-message') + 1]
        Path(report).write_text(result.stdout or '', encoding='utf-8')
        return SimpleNamespace(returncode=result.returncode,
                               reason=None if result.returncode == 0 else 'process_failed')


class CodexTaskExecution:
    def __init__(self, db, executor, *, check_retry=None):
        self.db, self.executor = db, executor
        self.check_retry = check_retry

    def _executor_key(self):
        if isinstance(self.executor, ClaudeCodeProcessExecutor):
            return f'vscode:{self.executor.version}:{self.executor.expected_sha256}:claude_code'
        if isinstance(self.executor,CodexProcessExecutor):
            return 'codex-process:npm-'+self.executor.version+':'+self.executor.expected_sha256+':node-repl-disabled'
        if getattr(self.executor, 'executor_name', None):
            return 'injected:' + self.executor.executor_name
        if getattr(self.executor,'is_mock',False): return 'mock'
        cls=type(self.executor)
        return 'injected:'+getattr(self.executor, 'executor_name', cls.__module__+'.'+cls.__qualname__)

    def check_executor(self, data):
        if data.get('executor_key') != self._executor_key():
            raise ValueError('executor differs from preview; obtain a new execution approval')
        if isinstance(self.executor, CodexProcessExecutor):
            if not data.get('execution_model') or data['execution_model'] != self.executor.resolve_model():
                raise ValueError('Codex 执行模型与预览不一致，请重新创建执行预览并确认。')

    def preview(self, user, session, task_id, repository, worktree, *, files, tests, timeout=1800,
                plan_ref=None, retry_of=None):
        if retry_of and (not plan_ref or not self.check_retry):
            raise ValueError('重新预览需要核验原执行和原批准计划。')
        if isinstance(self.executor,CodexProcessExecutor) and plan_ref is None:
            self.executor.preflight()
        if not self.db.execute('PRAGMA database_list').fetchone()['file']:
            raise ValueError('file-backed database required for durable execution receipts')
        router = AgentRouter(self.db)
        current = router.scopes.current(user)
        resolved = router._task(user, current.project_id, task_id[:8]) if current else None
        if not resolved or resolved[0]['task_id'] != task_id: raise ValueError('current scoped Task required')
        if not self.db.execute('SELECT 1 FROM harness_sessions WHERE session_id=? AND user_ref=?',(session,user)).fetchone():
            raise ValueError('original owned session required')
        task, goal, project = resolved; root = codex_cli._workspace(repository)
        _check_filters(root)
        with transaction(self.db):
            approved_plan = None
            if plan_ref is not None:
                _, approved_plan = require_approved_plan(self.db, user, session, plan_ref)
            active = self.db.execute("SELECT * FROM agent_handoffs WHERE task_id=? AND status IN ('pending','ready','needs_verification')",(task_id,)).fetchone()
            if retry_of and active and self.db.execute(
                    'SELECT 1 FROM codex_executions WHERE handoff_id=? AND execution_id=?',
                    (active['handoff_id'], retry_of)).fetchone():
                # The immutable execution receipt remains on its original handoff.
                if not router.cancel(user, project.project_id, active['handoff_id'][:8]):
                    raise ValueError('原执行交接已变化。')
                active = None
            if retry_of and active and active['status'] == 'pending':
                # Reissuing an expired/cancelled preview also renews its handoff's TTL.
                active = None
            if not active:
                proposed = router.preview(user, project.project_id, task_id[:8],
                                           'ClaudeCode' if getattr(self.executor, 'executor_name', 'codex') == 'claude_code' else 'Codex')
                if not proposed: raise ValueError('handoff preview unavailable')
                active = router.detail(user,project.project_id,proposed[0][:8])
            if self.db.execute('SELECT 1 FROM codex_executions WHERE handoff_id=?',(active['handoff_id'],)).fetchone():
                raise ValueError('previous execution must be reviewed; never replay')
            data = dict(task_id=task_id,goal_id=goal['goal_id'],goal_revision=goal['revision'],
                task_updated_at=task['updated_at'],handoff_id=active['handoff_id'],repo=str(root),executor_key=self._executor_key(),
                worktree=str(Path(worktree).absolute()),base=_git(root,'rev-parse','HEAD').decode().strip(),
                source_hash=_source_hash(root),files=sorted(files),tests=list(tests),timeout=timeout)
            if approved_plan is not None:
                data['approved_plan'] = approved_plan
            if retry_of:
                data['retry_of'] = retry_of
                self.check_retry(self.db, user, session, data)
            if isinstance(self.executor, CodexProcessExecutor):
                data['execution_model'] = self.executor.resolve_model()
            command = execution_command(data)
            label = execution_label(self.db,user,command, getattr(self.executor, 'executor_name', 'codex'))
            approval = ControlApproval(self.db).preview(session,user,command,project.project_id)
            if not approval: raise ValueError('execution approval unavailable')
        return {'text':label,'code':approval[0]}

    def confirm(self, user, session, code=None):
        data, execution = self.reserve(user, session, code)
        return self.run_reserved(user, data, execution)

    def reserve(self, user, session, code=None, *, request_id=None, on_reserve=None, plan_bound=False):
        if self.db.in_transaction:
            raise ValueError('execution admission requires an independent short transaction')
        row = self.db.execute("SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=? AND status='pending'",(session,user)).fetchone()
        prefix = PLAN_EXECUTION_PREFIX if plan_bound else (CLAUDE_PREFIX if getattr(self.executor, 'executor_name', 'codex') == 'claude_code' else PREFIX)
        if not row or not row['command'].startswith(prefix): raise ValueError('no pending execution approval')
        data = json.loads(row['command'][len(prefix):])
        if plan_bound != ('approved_plan' in data) or (plan_bound and code is None):
            raise ValueError('independent plan-bound execution confirmation required')
        self.check_executor(data)
        if isinstance(self.executor,CodexProcessExecutor):
            if plan_bound:
                self.executor._environment(os.environ)  # No process before approval; run() still performs full preflight.
            else:
                self.executor.preflight()
        _validate(self.db,user,data, executor_name=getattr(self.executor, 'executor_name', 'codex'))
        with transaction(self.db):
            task, goal, project, handoff = _validate(self.db,user,data, executor_name=getattr(self.executor, 'executor_name', 'codex'))
            if plan_bound:
                require_approved_plan(self.db, user, session, data['approved_plan'])
                suffix = '-p'+plan_claim_key(user, session, data)
                if not request_id or not request_id.endswith(suffix):
                    raise ValueError('plan-bound execution reservation required')
                retry = data.get('retry_of')
                if retry:
                    if not self.check_retry:
                        raise ValueError('重新执行需要核验原失败交付。')
                    self.check_retry(self.db, user, session, data)
                # A returned worker may still be running independent verification.
                # Final Evidence is written only after the worker has finished collecting it.
                if self.db.execute("""SELECT 1 FROM codex_executions e JOIN agent_handoffs h USING (handoff_id)
                    WHERE e.user_ref=? AND (e.status='running'
                      OR ((e.request_id LIKE ? OR h.task_id=?) AND (? IS NULL OR h.task_id<>?))
                      OR (length(e.request_id)=128 AND e.request_id GLOB 'orch-*-p*'
                        AND e.status IN ('returned','failed') AND NOT EXISTS (
                          SELECT 1 FROM goal_progress_evidence g WHERE g.user_ref=e.user_ref
                            AND g.goal_id=h.goal_id AND CASE WHEN json_valid(g.source_ref)
                              THEN json_extract(g.source_ref, '$.execution_id') END=e.execution_id)))""",
                    (user, '%'+suffix, data['task_id'], retry, data['task_id'])).fetchone():
                    raise ValueError('Task already in progress or plan previously reserved; never replay')
            approved, error = ControlApproval(self.db).claim(
                session, user, code,
                execution_command=row['command'] if (plan_bound or getattr(self.executor, 'executor_name', 'codex') == 'claude_code') else None)
            if approved != row['command']: raise ValueError(error or 'approval changed')
            if handoff['status']=='pending' and not AgentRouter(self.db).confirm(user,project.project_id,handoff['approval_code']):
                raise ValueError('handoff approval expired or changed')
            execution = codex_cli._reserve_execution(self.db, user, project.project_id,
                data['handoff_id'], data['worktree'], request_id or 'codex-task-'+data['handoff_id'], data['base'],
                getattr(self.executor, 'executor_name', 'codex'))
            if on_reserve is not None:
                on_reserve(data, dict(execution), row['command'])
        return data, dict(execution)

    def run_reserved(self, user, data, execution, *, active_check=None, on_phase=None,
                     on_process=None, monitored_tests=False, before_finish=None, plan_session=None):
        if self.db.in_transaction:
            raise ValueError('reservation must commit before background execution')
        project = AgentRouter(self.db).scopes.current(user)
        if not project or project.project_id != execution['project_id']:
            raise ValueError('reserved project unavailable')
        db_file = self.db.execute('PRAGMA database_list').fetchone()['file']
        folder = Path(db_file).parent/'codex-deliveries'/data['handoff_id']
        if codex_cli._redirected(folder.parent): raise ValueError('redirected delivery directory')
        folder.mkdir(parents=True,exist_ok=False)
        result = dict(status='unknown',reason=None,exit_code=None,files=[],tests=[],review='needs_verification',
            stdout_path=str(folder/'stdout.log'),stderr_path=str(folder/'stderr.log'),diff_path=str(folder/'diff.patch'),
            billing=dict(source='Claude Code account' if getattr(self.executor, 'executor_name', '') == 'claude_code'
                         else 'Codex account',usage='UNKNOWN',cost='UNKNOWN'),
            runtime_unittest_boundary='host process; outside Codex sandbox',loopback_isolation='UNVERIFIED')
        if 'execution_model' in data:
            result['execution_model'] = data['execution_model']
        def active():
            if active_check is not None and not active_check():
                return False
            resolved=AgentRouter(self.db)._task(user,project.project_id,data['task_id'][:8])
            _check_filters(Path(data['repo']))
            source_matches=_source_hash(Path(data['repo']))==data['source_hash']
            return bool(resolved and source_matches and
                        deadline_state(resolved[1]['deadline_note'],datetime.now(timezone.utc)) in ('future','unlimited'))
        def approved_plan():
            return require_approved_plan(self.db, user, plan_session, data['approved_plan'])[0]

        def runner(argv, **options):
            # Force noninteractive permissions and disable network in the existing Codex sandbox.
            argv[1:1] = ['-c','approval_policy="never"','-c','sandbox_workspace_write.network_access=false',
                         '-c','sandbox_workspace_write.writable_roots=[]']
            if 'execution_model' in data:
                index = argv.index('exec') + 1
                argv[index:index] = ['--model', data['execution_model']]
            prompt = options['input']
            if 'approved_plan' in data:
                plan = approved_plan()
                prompt += '\n已批准的计划（不能扩大文件权限）：'+_json(plan['sections'])
            prompt+='\n仅修改这些相对文件：'+_json(data['files'])+'。不提交 Git，不访问网络，不修改原目录。'
            with Path(result['stdout_path']).open('x',encoding='utf-8') as out, Path(result['stderr_path']).open('x',encoding='utf-8') as err:
                try:
                    response=self.executor.run(argv,prompt,stdout=out,stderr=err,db_file=db_file,user_ref=user,
                        project_id=project.project_id,handoff_id=data['handoff_id'],timeout=data['timeout'],active=active,
                        on_process=on_process or (None if isinstance(self.executor, ClaudeCodeProcessExecutor)
                                                  else lambda process: None))
                except subprocess.TimeoutExpired:
                    result['reason']='timeout'
                    result['exception'] = dict(type='TimeoutExpired', traceback=traceback.format_exc())
                    raise
                except BaseException as exc:
                    result['reason'] = type(exc).__name__+': '+str(exc)
                    result['exception'] = dict(type=type(exc).__name__, traceback=traceback.format_exc())
                    raise
            result['reason']=response.reason
            return response
        try:
            if on_phase is not None: on_phase('starting')
            if 'approved_plan' in data:
                approved_plan()
                if isinstance(self.executor,CodexProcessExecutor):
                    self.executor._environment(os.environ)
            if not active(): raise ValueError('cancelled_or_scope_changed_before_worktree')
            hooks=folder/'empty-hooks';hooks.mkdir()
            _git(Path(data['repo']),'-c','core.hooksPath='+str(hooks),'worktree','add','--detach',data['worktree'],data['base'])
            path=codex_cli._workspace(data['worktree'])
            if not active(): raise ValueError('source or Goal changed before launch')
            failure = {}
            result['status']=codex_cli._execute_reserved(self.db,user,execution['execution_id'],runner=runner,
                executable=getattr(self.executor,'executable',None),failure=failure,
                executor=getattr(self.executor, 'executor_name', 'codex'))
            if failure:
                result['exception'] = failure
                result['reason'] = result['reason'] or failure['type']+': '+failure['message']
            if not active(): raise ValueError('original_scope_changed')
            self._capture(data,result)
            if result['status']=='returned':
                if on_phase is not None: on_phase('verifying')
                for selector in data['tests']:
                    command=[sys.executable,'-B','-m','unittest',selector]
                    if not active(): raise ValueError('cancelled_or_scope_changed_before_verification')
                    log=folder/('test-'+str(len(result['tests']))+'.log')
                    if monitored_tests:
                        outcome = {}
                        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                            code = codex_cli._run_monitored(command, '', db_file, user, project.project_id,
                                data['handoff_id'], stdout=out, stderr=err, timeout=data['timeout'],
                                outcome=outcome, active=active, process_observer=on_process, cwd=str(path),
                                executor=getattr(self.executor, 'executor_name', 'codex'))
                            out.seek(0); err.seek(0)
                            log.write_bytes(out.read()+b'\nSTDERR\n'+err.read())
                        if code is None:
                            result['reason'] = outcome.get('reason', 'unknown')
                            result['tests'].append(dict(command=command, exit_code=None, outcome='unknown',
                                source='runtime', log=str(log), sha256=hashlib.sha256(log.read_bytes()).hexdigest()))
                            raise ValueError('independent_verification_interrupted')
                    else:
                        run=subprocess.run(command,cwd=path,capture_output=True,timeout=data['timeout'],check=False)
                        code = run.returncode
                        log.write_bytes(run.stdout+b'\nSTDERR\n'+run.stderr)
                    result['tests'].append(dict(command=command,exit_code=code,source='runtime',log=str(log),sha256=hashlib.sha256(log.read_bytes()).hexdigest()))
                if not active(): raise ValueError('original_scope_changed')
                self._capture(data,result)  # Tests may create files; enforce the same scope afterwards.
        except BaseException as exc:
            result['status']='unknown';result['reason']=result['reason'] or ('timeout' if isinstance(exc,subprocess.TimeoutExpired) else type(exc).__name__+': '+str(exc))
            result.setdefault('exception', dict(type=type(exc).__name__, traceback=traceback.format_exc()))
            if Path(data['worktree']).is_dir():
                try: self._capture(data,result)
                except (ValueError,OSError,subprocess.SubprocessError): pass
            if before_finish is not None: before_finish(result)
            self._finish(user,data,result,folder)
            if not isinstance(exc,Exception): raise
            return result
        if before_finish is not None: before_finish(result)
        self._finish(user,data,result,folder)
        return result

    def _capture(self, data, result):
        path=Path(data['worktree']);base=data['base']
        names=set(_git(path,'diff','--no-ext-diff','--no-textconv','--name-only','-z',base).decode().strip('\0').split('\0'))
        untracked=set(_git(path,'ls-files','--others','-z').decode().strip('\0').split('\0'))
        names=(names|untracked)-{''}
        diff=_git(path,'diff','--no-ext-diff','--no-textconv','--binary',base)
        files=[]
        for name in sorted(names):
            _relative(name)
            if not (path/name).exists(): files.append(dict(path=name,sha256=None,deleted=True));continue
            file,_=AgentArtifactStore._file(path,name)
            files.append(dict(path=name,sha256=AgentArtifactStore._hash(file),deleted=False))
            if name in untracked: diff+=_git(path,'diff','--no-index','--no-ext-diff','--no-textconv','--binary','--','/dev/null',name,ok=(0,1))
        Path(result['diff_path']).write_bytes(diff);result['files']=files
        if names-set(data['files']): raise ValueError('scope_violation: '+', '.join(sorted(names-set(data['files']))))

    def _finish(self, user, data, result, folder):
        name = 'Claude Code' if getattr(self.executor, 'executor_name', '') == 'claude_code' else 'Codex'
        execution=self.db.execute('SELECT * FROM codex_executions WHERE handoff_id=?',(data['handoff_id'],)).fetchone()
        result['execution_id']=execution['execution_id'] if execution else None
        result['exit_code']=execution['exit_code'] if execution else None
        router=AgentRouter(self.db);project_id=self.db.execute('SELECT project_id FROM personal_goals WHERE goal_id=?',(data['goal_id'],)).fetchone()[0]
        with transaction(self.db):
            if execution and result['status']=='unknown':
                self.db.execute("UPDATE codex_executions SET status='unknown' WHERE execution_id=?",(execution['execution_id'],))
            if result['status']=='returned' and router.record_return(user,project_id,data['handoff_id'][:8],f'{name} 已返回；文件与独立测试记录待用户验收'):
                for item in result['files']:
                    if not item['deleted']: AgentArtifactStore(self.db).register(user,project_id,data['handoff_id'][:8],item['path'])
            evidence=uuid4().hex
            result['evidence_id']=evidence
            result['file_hashes']={str(path):AgentArtifactStore._hash(path) for path in folder.iterdir() if path.is_file()}
            failed=sum(item['exit_code']!=0 for item in result['tests'])
            result['summary']=(f"本次 {name} {'已返回' if result['status']=='returned' else '未成功完成，需人工检查'}；"
                f"记录 {len(result['files'])} 个变更文件，独立测试 {len(result['tests'])} 项，其中失败 {failed} 项。"
                "文件和证据待你验收，任务与目标均未自动完成。不自动重试或继续下一个任务。")
            source=dict(task_id=data['task_id'],execution_id=result['execution_id'],handoff_id=data['handoff_id'],
                        result_path=str(folder/'result.json'),result_sha256=hashlib.sha256(_json(result).encode()).hexdigest(),result=result)
            self.db.execute("INSERT INTO goal_progress_evidence (evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,source_ref,valid,recorded_at) VALUES (?,?,?,?,'pending_verification',?,?,0,?)",
                (evidence,data['goal_id'],user,data['goal_revision'],f'{name} Task 执行待核验：'+result['status'],_json(source),datetime.now(timezone.utc).isoformat()))
        (folder/'result.json').write_text(_json(result),encoding='utf-8')


def main(argv=None, *, executor=None):
    """Explicit local interface; never called by control-only Listener assembly."""
    import argparse
    from contextlib import closing
    from runtime.cli.__main__ import windows_sid, binding
    from runtime.database.connection import connect, require_schema
    parser=argparse.ArgumentParser(description='Single session-approved Codex Task in an isolated worktree')
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--binding',type=Path,required=True)
    parser.add_argument('--session',required=True)
    parser.add_argument('--proposal',type=Path,help='preview JSON: task_id,repository,worktree,files,tests,timeout')
    parser.add_argument('action',choices=('preview','confirm','cancel'))
    args=parser.parse_args(argv)
    try:
        if not args.db.is_absolute() or not args.db.is_file(): raise ValueError('explicit existing absolute database required')
        sid=windows_sid();user=binding(args.binding,sid)
        with closing(connect(args.db)) as db:
            require_schema(db)
            if not db.execute("SELECT 1 FROM conversation_sessions WHERE channel='cli' AND sender_ref=? AND user_ref=? AND harness_session_ref=?",
                              (sid,user,args.session)).fetchone(): raise ValueError('original CLI session binding required')
            service=CodexTaskExecution(db,executor if executor is not None else CodexProcessExecutor())
            if args.action=='preview':
                data=json.loads(args.proposal.read_text(encoding='utf-8')) if args.proposal else None
                if not isinstance(data,dict): raise ValueError('explicit preview proposal required')
                result=service.preview(user,args.session,**data)['text']
            elif args.action=='confirm': result=service.confirm(user,args.session)['summary']
            else:
                row=db.execute("SELECT command FROM natural_control_approvals WHERE session_id=? AND user_ref=? AND status='pending'",(args.session,user)).fetchone()
                if not row or not row[0].startswith(PREFIX): raise ValueError('no pending Codex execution')
                ControlApproval(db).cancel(args.session,user);result='已取消本次执行预览，没有启动 Codex。'
        print(result);return 0
    except (ValueError,OSError,RuntimeError,subprocess.SubprocessError) as exc:
        parser.exit(2,'Codex 任务未继续：'+str(exc)+'\n')


if __name__=='__main__': sys.exit(main())
