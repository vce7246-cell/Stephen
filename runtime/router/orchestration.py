"""Background coordination of the existing Task executor; real use is plan-bound only.

The database reservation is authoritative. The sidecar binds the original session
and proposal and records phases; it is never a second execution queue or a replay
instruction. A lost worker is UNKNOWN, never an invitation to restart.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import traceback
from uuid import uuid4

from runtime.conversation.control_approval import ControlApproval
from runtime.database.connection import connect, require_schema
from runtime.router import codex_cli
from runtime.router.task_execution import (ClaudeCodeProcessExecutor, CodexProcessExecutor, CodexTaskExecution, PREFIX,
                                           PLAN_EXECUTION_PREFIX, _check_filters, _git, _json, execution_command, plan_claim_key)
from runtime.scope.store import ScopeStore


_jobs = {}
_lock = threading.RLock()


class CodexOrchestrationService:
    def __init__(self, database_path, executor, *, execution_enabled=True, plan_bound=False):
        if not isinstance(database_path, (str, Path)):
            raise ValueError('explicit database path, not a shared SQLite connection, required')
        self.path = Path(database_path)
        if not self.path.is_absolute() or not self.path.is_file() or codex_cli._redirected(self.path):
            raise ValueError('existing nonredirected database required; no implicit initialization')
        process_types = (CodexProcessExecutor, ClaudeCodeProcessExecutor)
        is_process = isinstance(executor, process_types)
        if not ((plan_bound and type(executor) in process_types)
                or (not is_process and getattr(executor, 'is_mock', False))):
            raise ValueError('legacy orchestration requires Mock; real execution requires plan-bound mode')
        self.executor, self.plan_bound = executor, plan_bound
        self.execution_enabled = bool(execution_enabled)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='codex-task')
        self.owned = set()
        self.closed = False

    def _file(self, execution_id, suffix='.json'):
        if not re.fullmatch('[0-9a-f]{32}', execution_id):
            raise ValueError('full execution ID required')
        directory = self.path.parent/'codex-orchestration'
        if codex_cli._redirected(directory):
            raise ValueError('redirected orchestration directory')
        path = directory/(execution_id+suffix)
        if codex_cli._redirected(path):
            raise ValueError('redirected orchestration record')
        return path

    def _write(self, record):
        # Windows cannot replace a file while a reader holds a non-delete-sharing
        # handle. Keep same-process readers outside this atomic replacement.
        with _lock:
            path = self._file(record['execution_id'])
            path.parent.mkdir(exist_ok=True)
            temp = path.with_suffix('.'+uuid4().hex+'.tmp')
            with temp.open('x', encoding='utf-8') as file:
                file.write(_json(record))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, path)

    @staticmethod
    def _key(user, session, code):
        if not isinstance(code, str) or not re.fullmatch('[0-9a-fA-F]{8}', code):
            raise ValueError('original approval association required')
        return 'orch-'+hashlib.sha256(_json([user, session, code.lower()]).encode()).hexdigest()

    def _bound(self, db, user, session, execution_id):
        row = db.execute('SELECT * FROM codex_executions WHERE execution_id=? AND user_ref=?',
                         (execution_id, user)).fetchone()
        with _lock:
            record = json.loads(self._file(execution_id).read_text(encoding='utf-8'))
        project = ScopeStore(db).current(user)
        if (not row or record['user'] != user or record['session'] != session
                or record['execution_id'] != execution_id or not project
                or project.project_id != row['project_id']):
            raise ValueError('execution user, session or project mismatch')
        data = record['data']
        request_id = self._request_id(user, session, record['approval_key'], execution_command(data))
        if (self.plan_bound != ('approved_plan' in data)
                or record['approval_key'] != self._key(user, session, record['approval_code'])
                or row['request_id'] != request_id
                or row['handoff_id'] != record['data']['handoff_id']
                or row['workspace'] != record['data']['worktree']):
            raise ValueError('execution reservation binding changed')
        return dict(row), record

    def _request_id(self, user, session, key, command):
        digest = hashlib.sha256(command.encode()).hexdigest()[:32]
        suffix = ''
        if self.plan_bound:
            data = json.loads(command[len(PLAN_EXECUTION_PREFIX):])
            suffix = '-p'+plan_claim_key(user, session, data)
        return key+'-'+digest+suffix

    def submit(self, user, session, code):
        """Atomically consume approval/reserve once; launch only after commit."""
        if self.closed:
            raise ValueError('orchestration service closed')
        key = self._key(user, session, code)
        # Protect scheduling in this process. SQLite/UNIQUE and the launch marker
        # remain the cross-connection, persistent at-most-once boundaries.
        with _lock, closing(connect(self.path)) as db:
            require_schema(db)
            prior = db.execute('SELECT execution_id FROM codex_executions WHERE user_ref=? '
                               'AND request_id LIKE ?', (user, key+'-%')).fetchall()
            if prior:
                if len(prior) != 1:
                    raise ValueError('ambiguous original execution')
                return self.get_status(user, session, prior[0]['execution_id'])
            def reserved(data, execution, command):
                self._write(dict(execution_id=execution['execution_id'], user=user, session=session,
                    approval_key=key, approval_code=code.lower(), data=data, owner_pid=os.getpid(), phase='starting',
                    updated_at=datetime.now(timezone.utc).isoformat()))
            row = db.execute("SELECT command FROM natural_control_approvals WHERE session_id=? "
                             "AND user_ref=? AND status='pending' AND approval_code=?",
                             (session, user, code.lower())).fetchone()
            prefix = PLAN_EXECUTION_PREFIX if self.plan_bound else PREFIX
            if not row or not row['command'].startswith(prefix):
                raise ValueError('no matching pending execution approval')
            request_id = self._request_id(user, session, key, row['command'])
            try:
                _, execution = CodexTaskExecution(db, self.executor, check_retry=self.check_retry).reserve(
                    user, session, code, request_id=request_id, on_reserve=reserved, plan_bound=self.plan_bound)
            except ValueError:
                # Another process may have committed this exact approval while
                # this caller waited for SQLite's writer lock. Observe, never retry.
                prior = db.execute('SELECT execution_id FROM codex_executions WHERE user_ref=? AND request_id=?',
                                   (user, request_id)).fetchone()
                if prior:
                    return self.get_status(user, session, prior['execution_id'])
                raise
            execution_id = execution['execution_id']
            job = dict(process=None, processes=[], future=None, phase='starting')
            _jobs[(str(self.path), execution_id)] = job
            self.owned.add(execution_id)
            try:
                job['future'] = self.pool.submit(self._run, user, session, execution_id, job)
            except BaseException as exc:
                db.execute("UPDATE codex_executions SET status='unknown',finished_at=? WHERE execution_id=?",
                           (datetime.now(timezone.utc).isoformat(), execution_id))
                _, record = self._bound(db, user, session, execution_id)
                self._write(dict(record, phase='unknown', error_type=type(exc).__name__))
                raise
        return self.get_status(user, session, execution_id)

    def _run(self, user, session, execution_id, job):
        # No caller connection is used on this thread, including the active checks.
        with closing(connect(self.path)) as db:
            try:
                execution, record = self._bound(db, user, session, execution_id)
                def phase(value):
                    job['phase'] = value
                    record.update(phase=value, updated_at=datetime.now(timezone.utc).isoformat())
                    self._write(record)
                def process(value):
                    job['process'] = value
                    job['processes'].append(value)
                    phase('verifying' if job['phase'] == 'verifying' else 'running')
                def finish(result):
                    observed = job['process']
                    alive = any(p.poll() is None for p in job['processes'])
                    result['process_observation'] = dict(observed=observed is not None,
                        alive=alive, exit_code=observed.poll() if observed is not None else None,
                        processes=[dict(pid=getattr(p, 'pid', None), exit_code=p.poll()) for p in job['processes']],
                        stop_requested=self._file(execution_id, '.stop').exists())
                    if alive:
                        result['status'], result['reason'] = 'unknown', 'process_exit_not_verified'
                result = CodexTaskExecution(db, self.executor).run_reserved(
                    user, record['data'], execution,
                    active_check=lambda: not self._file(execution_id, '.stop').exists(),
                    on_phase=phase, on_process=process, monitored_tests=True, before_finish=finish,
                    plan_session=session if self.plan_bound else None)
                phase(self._terminal(result, job))
            except BaseException as exc:
                db.execute("""UPDATE codex_executions SET status='unknown',finished_at=?
                    WHERE execution_id=? AND (status='running' OR (? AND NOT EXISTS (
                        SELECT 1 FROM goal_progress_evidence WHERE user_ref=?
                          AND CASE WHEN json_valid(source_ref)
                            THEN json_extract(source_ref, '$.execution_id') END=?)))""",
                    (datetime.now(timezone.utc).isoformat(), execution_id, self.plan_bound, user, execution_id))
                if 'record' in locals():
                    self._write(dict(record, phase='unknown', error_type=type(exc).__name__,
                                     traceback=traceback.format_exc()))
                else:
                    with self._file(execution_id, '.error.json').open('x', encoding='utf-8') as file:
                        file.write(_json(dict(execution_id=execution_id, phase='unknown',
                            error_type=type(exc).__name__, traceback=traceback.format_exc())))

    @staticmethod
    def _terminal(result, job):
        if job and any(p.poll() is None for p in job['processes']):
            return 'unknown'
        observation = result.get('process_observation', {})
        if observation.get('alive'):
            return 'unknown'
        if observation.get('stop_requested') and result['status'] == 'unknown':
            return 'cancelled'
        if result.get('reason') == 'timeout' or result.get('exception', {}).get('type') == 'TimeoutExpired':
            return 'timeout'
        if result['status'] == 'failed' or any(t['exit_code'] for t in result['tests']):
            return 'failed'
        if result['status'] == 'returned':
            return 'returned'
        return 'unknown'

    def _result(self, db, row, record):
        path = self.path.parent/'codex-deliveries'/row['handoff_id']/'result.json'
        if codex_cli._redirected(path) or codex_cli._redirected(path.parent):
            raise ValueError('redirected result')
        raw = path.read_bytes()
        sources = db.execute('SELECT source_ref FROM goal_progress_evidence WHERE user_ref=? AND goal_id=?',
                             (row['user_ref'], record['data']['goal_id']))
        source = next((s for r in sources if r[0] and r[0].startswith('{')
                       for s in [json.loads(r[0])] if s.get('execution_id') == row['execution_id']), None)
        result = json.loads(raw)
        if (not source or source.get('task_id') != record['data']['task_id']
                or source.get('result_sha256') != hashlib.sha256(raw).hexdigest()
                or source.get('result') != result):
            raise ValueError('result does not match original pending Evidence')
        for name, digest in result['file_hashes'].items():
            file = Path(name)
            if (file.parent != path.parent or codex_cli._redirected(file)
                    or hashlib.sha256(file.read_bytes()).hexdigest() != digest):
                raise ValueError('saved execution attachment changed')
        from runtime.router.artifacts import AgentArtifactStore
        for item in result['files']:
            if item['deleted']:
                if (Path(row['workspace'])/item['path']).exists():
                    raise ValueError('deleted execution file reappeared')
            else:
                file, _ = AgentArtifactStore._file(row['workspace'], item['path'])
                if AgentArtifactStore._hash(file) != item['sha256']:
                    raise ValueError('execution file changed after collection')
                if result['status'] == 'returned' and not db.execute(
                        "SELECT 1 FROM agent_artifacts WHERE execution_id=? AND task_id=? "
                        "AND user_ref=? AND project_id=? AND relative_path=? AND sha256=? "
                        "AND status IN ('pending','checked') AND invalid_reason IS NULL",
                        (row['execution_id'], record['data']['task_id'], row['user_ref'], row['project_id'],
                         item['path'], item['sha256'])).fetchone():
                    raise ValueError('collected file lacks a valid registered Artifact')
        return result

    def check_retry(self, db, user, session, proposal):
        """Authorize a new preview only from the latest, provably empty failed attempt."""
        prior = proposal['retry_of']
        row, record = self._bound(db, user, session, prior)
        latest = db.execute("""SELECT e.execution_id FROM codex_executions e JOIN agent_handoffs h USING(handoff_id)
            WHERE h.task_id=? ORDER BY e.rowid DESC LIMIT 1""", (proposal['task_id'],)).fetchone()
        original = record['data']
        scope = ('approved_plan', 'task_id', 'task_updated_at', 'goal_id', 'goal_revision', 'repo', 'base',
                 'source_hash', 'files', 'tests', 'timeout', 'executor_key')
        if (not latest or latest[0] != prior or any(original.get(key) != proposal.get(key) for key in scope)
                or row['status'] != 'failed' or row['exit_code'] in (None, 0)):
            raise ValueError('只有当前计划最近一次已核实失败且范围未变的执行才能重新预览。')
        result = self._result(db, row, record)
        state = self.get_status(user, session, prior)
        observed = result.get('process_observation', {})
        diff = result.get('diff_path')
        if (state['phase'] != 'failed' or state['process_alive'] or state['stop_requested']
                or result['status'] != 'failed' or result['exit_code'] != row['exit_code']
                or observed.get('observed') is not True or observed.get('alive') is not False
                or observed.get('stop_requested') is not False or observed.get('exit_code') != row['exit_code']
                or result['files'] != [] or result['file_hashes'].get(diff) != hashlib.sha256(b'').hexdigest()
                or not diff or Path(diff).name != 'diff.patch'):
            raise ValueError('只有已核实进程退出且没有文件改动的失败执行才能重新预览。')
        tree = Path(original['worktree'])
        if codex_cli._redirected(tree) or codex_cli._workspace(tree) != tree:
            raise ValueError('上次执行的工作树已变化。')
        _check_filters(tree)
        common_dir = ('rev-parse', '--path-format=absolute', '--git-common-dir')
        tracked = _git(tree, 'ls-files', '-v', '-z').split(b'\0')
        if (_git(tree, *common_dir) != _git(original['repo'], *common_dir)
                or _git(tree, 'rev-parse', 'HEAD').decode().strip() != original['base']
                or any(entry and entry[:1] != b'H' for entry in tracked)
                or _git(tree, 'status', '--porcelain=v1', '--untracked-files=all')
                or _git(tree, 'ls-files', '--others', '-z')):
            raise ValueError('上次执行的工作树已有改动，请先核对原交付。')

    def get_status(self, user, session, execution_id=None):
        with closing(connect(self.path)) as db:
            if execution_id is None:
                pending = db.execute("SELECT command FROM natural_control_approvals WHERE session_id=? "
                                     "AND user_ref=? AND status='pending'", (session, user)).fetchone()
                current = ScopeStore(db).current(user)
                valid = pending and pending[0].startswith(PREFIX) and ControlApproval(db).pending(
                    session, user, pending[0], current.project_id if current else None)
                return dict(execution_id=None, phase='pending' if valid else 'unknown')
            row, record = self._bound(db, user, session, execution_id)
            job = _jobs.get((str(self.path), execution_id))
            live = bool(job and job['future'] and not job['future'].done())
            stopped = self._file(execution_id, '.stop').exists()
            alive = bool(job and any(p.poll() is None for p in job['processes']))
            phase = record['phase']
            reason = record.get('error_type')
            if not live or phase in ('returned', 'failed', 'timeout', 'cancelled', 'unknown'):
                try:
                    result = self._result(db, row, record)
                    phase = self._terminal(result, job)
                    reason = result.get('reason')
                    if phase == 'returned' and len(result['tests']) != len(record['data']['tests']):
                        phase = 'unknown'
                    if record.get('error_type'):
                        phase, reason = 'unknown', record['error_type']
                except (ValueError, OSError) as exc:
                    phase = 'unknown'
                    reason = type(exc).__name__
            elif phase == 'running' and not alive:
                phase = 'verifying'  # The observed process exited; collection is still active.
            return dict(execution_id=execution_id, phase=phase, database_status=row['status'],
                        process_alive=alive, stop_requested=stopped, reason=reason)

    def stop(self, user, session, execution_id):
        state = self.get_status(user, session, execution_id)
        if state['phase'] not in ('starting', 'running', 'verifying'):
            return state
        try:
            self._file(execution_id, '.stop').touch(exist_ok=False)
        except FileExistsError:
            pass
        return self.get_status(user, session, execution_id)

    def collect_result(self, user, session, execution_id):
        state = self.get_status(user, session, execution_id)
        if state['phase'] in ('starting', 'running', 'verifying'):
            return None
        with closing(connect(self.path)) as db:
            row, record = self._bound(db, user, session, execution_id)
            return self._result(db, row, record)

    def on_completion(self, user, session, execution_id, callback):
        """Observe this live worker only; never resume an orphan on subscription."""
        self.get_status(user, session, execution_id)
        with _lock:
            job = _jobs.get((str(self.path), execution_id))
            if self.closed or not job or not job['future']:
                return False
            future = job['future']
        future.add_done_callback(lambda _: callback())
        return True

    def submission_status(self, user, session, code):
        """Read a reservation after admission failed; never schedule or re-claim."""
        key = self._key(user,session,code)
        with closing(connect(self.path)) as db:
            rows = db.execute('SELECT execution_id FROM codex_executions WHERE user_ref=? AND request_id LIKE ?',
                              (user,key+'-%')).fetchall()
        if len(rows)!=1:raise ValueError('no unique original reservation')
        return self.get_status(user,session,rows[0]['execution_id'])

    def close(self):
        self.closed = True
        for execution_id in self.owned:
            job = _jobs.get((str(self.path), execution_id))
            if job and job['future'] and not job['future'].done():
                try:
                    self._file(execution_id, '.stop').touch(exist_ok=False)
                except FileExistsError:
                    pass
        self.pool.shutdown(wait=True)
        for execution_id in self.owned:
            _jobs.pop((str(self.path), execution_id), None)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
