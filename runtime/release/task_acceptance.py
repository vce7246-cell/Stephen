"""Opt-in, one-shot Task acceptance supervision; never grants business authority."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from zoneinfo import ZoneInfo

TITLE = 'README 本地链接检查边界测试'
SCOPE = '仅补充 scripts/test_readme_links.py 的边界测试，不修改其他文件'
CRITERIA = '覆盖外部 URL 跳过、纯锚点跳过、百分号编码路径解码；使用标准库 unittest 离线验证通过，不访问网络'
SUCCESS_CRITERIA = f'范围：{SCOPE}；验收：{CRITERIA}'
INPUTS = ('帮我创建一个任务：'+TITLE, SCOPE, CRITERIA, '确认')


class Clock:
    @staticmethod
    def wall(): return datetime.now(timezone.utc)
    @staticmethod
    def monotonic(): return time.monotonic()


class TrialJournal:
    def __init__(self, path, *, secrets=()):
        self.path = Path(path)
        self.secrets = tuple(x for x in secrets if isinstance(x, str) and x)
        self.lock = threading.Lock()

    def redact(self, value):
        text = str(value)
        for secret in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(secret, '[REDACTED]')
        text = re.sub(r'(?i)(bearer\s+)[^\s\"\'<>]+', r'\1[REDACTED]', text)
        text = re.sub(r'(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*)[^\s,;\"\'<>]+',
                      r'\1[REDACTED]', text)
        text = re.sub(r'(https?://)[^/\s:@]+:[^/\s@]+@', r'\1[REDACTED]@', text)
        return text

    def record(self, event, **data):
        def clean(value):
            if isinstance(value, str): return self.redact(value)
            if isinstance(value, dict): return {k:clean(v) for k,v in value.items()}
            if isinstance(value, (tuple,list)): return [clean(v) for v in value]
            return value
        data = clean(data)
        with self.lock, self.path.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'at': datetime.now(timezone.utc).isoformat(), 'event': event,
                                **data}, ensure_ascii=False)+'\n')

    def exception(self, component, stage, exc, **context):
        self.record('exception', component=component, stage=stage,
            exception_type=type(exc).__name__, message=self.redact(str(exc)),
            sqlite_errorcode=getattr(exc, 'sqlite_errorcode', None),
            sqlite_errorname=getattr(exc, 'sqlite_errorname', None),
            traceback=self.redact(''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))),
            pid=os.getpid(), thread=threading.current_thread().name, **context)


class TaskTrial:
    """Injected only for the explicitly approved four-message acceptance window."""
    def __init__(self, database_path, *, user_ref, sender_ref, session_id, project_id, goal_id,
                 journal, clock=None, start_at=None, start_monotonic=None, expected_revision=None):
        self.path = Path(database_path)
        self.user, self.sender, self.session = user_ref, sender_ref, session_id
        self.project, self.goal, self.journal = project_id, goal_id, journal
        self.clock = clock or Clock()
        self.start_at = start_at or self.clock.wall()
        self.start = self.clock.monotonic() if start_monotonic is None else start_monotonic
        if self.start_at.tzinfo is None: raise ValueError('aware trial start required')
        self.lock = threading.RLock()
        self.phase, self.inflight = 0, None
        self.stopped = self.complete = False
        self.preview_approval = None
        self.stage = 'preflight'
        self.baseline = self.observe()
        if (self.baseline['mode'] != self.project or not self.baseline['session_matches']
                or self.baseline['goal']['status'] != 'confirmed' or self.baseline['tasks']):
            raise ValueError('trial requires original project/session and confirmed Goal without Tasks')
        if expected_revision is not None and self.baseline['goal']['revision'] != expected_revision:
            raise ValueError('Goal revision differs from the approved trial')
        approval = self.baseline['approval']
        if (approval and approval['status'] == 'pending'
                and self.clock.wall() < datetime.fromisoformat(approval['expires_at'])):
            raise ValueError('effective pending approval exists; do not replace it')
        from runtime.database.connection import require_schema
        with closing(self.reader()) as d:
            require_schema(d)
            self.seen = {r[0] for r in d.execute('SELECT message_id FROM wecom_deliveries WHERE sender_ref=?', (self.sender,))}
            self.seen.update(r[0] for r in d.execute(
                "SELECT message_id FROM conversation_messages WHERE channel='wecom' AND sender_ref=?", (self.sender,)))
        self.journal.record('trial_preflight', goal_revision=self.baseline['goal']['revision'],
                            project=self.project, session=self.session)

    def reader(self):
        d = sqlite3.connect(self.path.as_uri()+'?mode=ro', uri=True)
        d.row_factory = sqlite3.Row
        d.execute('PRAGMA query_only=ON')
        return d

    def observe(self):
        """Targeted, read-only state; no journal/busy PRAGMA changes or retry loop."""
        from runtime.scope.store import ScopeStore
        from runtime.cli.state import control_revision
        with closing(self.reader()) as d:
            d.execute('BEGIN')
            goal = d.execute('SELECT * FROM personal_goals WHERE goal_id=? AND user_ref=? AND project_id=?',
                             (self.goal, self.user, self.project)).fetchone()
            if goal is None: raise ValueError('trial Goal missing from scope')
            mode = ScopeStore(d).current(self.user)
            approval = d.execute('SELECT * FROM natural_control_approvals WHERE session_id=?', (self.session,)).fetchone()
            return {'goal': dict(goal), 'mode': mode.project_id if mode else None,
                'session_matches': d.execute("SELECT 1 FROM conversation_sessions WHERE channel='wecom' "
                    'AND sender_ref=? AND user_ref=? AND harness_session_ref=?',
                    (self.sender, self.user, self.session)).fetchone() is not None,
                'milestones': [dict(r) for r in d.execute('SELECT * FROM goal_milestones WHERE goal_id=? ORDER BY milestone_id', (self.goal,))],
                'tasks': [dict(r) for r in d.execute('SELECT * FROM personal_goal_tasks WHERE goal_id=? ORDER BY task_id', (self.goal,))],
                'approval': dict(approval) if approval else None, 'revision': control_revision(d, self.user)}

    def elapsed(self): return self.clock.monotonic()-self.start

    def reject(self, reason):
        if not self.stopped:
            self.journal.record('trial_stopped', stage=self.stage, reason=reason,
                                elapsed=self.elapsed(), remaining=300-self.elapsed())
        self.stopped = True
        return False

    def exception(self, stage, exc):
        self.journal.exception('listener', stage, exc, elapsed=self.elapsed(),
            remaining=300-self.elapsed(), connection_mode='mode=ro; query_only', phase=self.phase)
        self.reject('listener_exception')

    def tick(self):
        with self.lock:
            if self.stopped: return False
            elapsed = self.elapsed()
            if elapsed < 0 or elapsed >= 300: return self.reject('window_deadline')
            if self.phase < 3 and elapsed >= 180: return self.reject('preview_deadline')
            if self.phase == 3 and self.inflight is None and elapsed >= 240:
                return self.reject('confirmation_input_deadline')
            return True

    def _time_for_input(self):
        if not self.tick() or self.complete: return False
        cutoff = 150 if self.phase < 3 else 240
        return self.elapsed() < cutoff or self.reject('input_deadline')

    def admit(self, message):
        with self.lock:
            self.stage = 'admission'
            if not self._time_for_input(): return False
            if message.sender_ref != self.sender: return self.reject('wrong_sender')
            if message.message_id in self.seen: return self.reject('duplicate_message_id')
            created = getattr(message, 'created_at', None)
            try:
                received = datetime.fromisoformat(message.received_at)
                valid = (type(created) is int and received.tzinfo is not None
                    and received == datetime.fromtimestamp(created, timezone.utc)
                    and received >= self.start_at
                    and received <= self.clock.wall())
            except (ValueError, TypeError, OverflowError): valid = False
            if not valid: return self.reject('old_or_invalid_creation_time')
            if self.inflight is not None or message.text != INPUTS[self.phase]:
                return self.reject('wrong_message_stage')
            self.seen.add(message.message_id)
            self.inflight = message.message_id
            self.journal.record('admitted', phase=self.phase, message_id=message.message_id,
                created_at=created, received_at=message.received_at, elapsed=self.elapsed())
            return True

    def _stable(self, state):
        return (state['goal'] == self.baseline['goal'] and state['mode'] == self.project
                and state['session_matches'] and state['milestones'] == self.baseline['milestones'])

    def _pending(self, state):
        a = state['approval']
        command = f'创建目标任务 {self.goal[:8]}：{TITLE}；完成标准：{SUCCESS_CRITERIA}'
        return bool(a and a['status'] == 'pending' and a['command'] == command
            and a['user_ref'] == self.user and a['project_id'] == self.project
            and a['state_revision'] == state['revision'] == self.baseline['revision']
            and self.clock.wall() < datetime.fromisoformat(a['expires_at'])
            and datetime.now(timezone.utc) < datetime.fromisoformat(a['expires_at']))

    def before_process(self, message):
        with self.lock:
            self.stage = 'before_business'
            if not self._time_for_input() or self.inflight != message.message_id: return False
            state = self.observe()
            if not self._time_for_input(): return False
            if not self._stable(state) or state['tasks']: return self.reject('business_state_changed')
            if state['revision'] != self.baseline['revision']:
                return self.reject('control_state_changed')
            if self.phase == 3 and (not self._pending(state) or state['approval'] != self.preview_approval):
                return self.reject('approval_changed_or_expired')
            return self._time_for_input()

    def send_allowed(self):
        # No observation/IO on the allowed path; also checked at the HTTP send boundary.
        return self.tick()

    def before_send(self, message, response):
        with self.lock:
            self.stage = 'before_send'
            if not self.tick(): return False
            state = self.observe()
            if not self.send_allowed(): return False
            if not self._stable(state): return self.reject('business_state_changed')
            data = response.task_draft
            if not data or data.get('project_id') != self.project or data.get('goal_id') != self.goal:
                return self.reject('response_scope_mismatch')
            if self.phase < 3 and state['tasks']: return self.reject('unexpected_task')
            if self.phase == 2:
                if not self._pending(state): return self.reject('preview_approval_invalid')
                self.preview_approval = state['approval']
            if self.phase == 3:
                tasks = state['tasks']
                if (len(tasks) != 1 or tasks[0]['title'] != TITLE or tasks[0]['success_criteria'] != SUCCESS_CRITERIA
                        or tasks[0]['status'] != 'planned' or tasks[0]['necessity'] != 'required'
                        or tasks[0]['user_ref'] != self.user or state['approval']['status'] != 'consumed'
                        or state['approval']['approval_code'] != self.preview_approval['approval_code']):
                    return self.reject('created_task_mismatch')
            return self.send_allowed()

    def delivered(self, message, response):
        with self.lock:
            self.stage = 'sent_verification'
            if not self.tick(): return False
            state = self.observe()
            if not self._stable(state): return self.reject('business_state_changed')
            with closing(self.reader()) as d:
                delivery = d.execute('SELECT status,sender_ref FROM wecom_deliveries WHERE message_id=?',
                                     (message.message_id,)).fetchone()
            if not delivery or delivery['status'] != 'sent' or delivery['sender_ref'] != self.sender:
                return self.reject('delivery_not_verified_sent')
            if self.phase == 2 and (self.elapsed() >= 180 or not self._pending(state)
                                   or self.preview_approval != state['approval']):
                return self.reject('preview_deadline_or_approval_changed')
            self.journal.record('step_sent', phase=self.phase, message_id=message.message_id,
                text=response.text, elapsed=self.elapsed(), remaining=300-self.elapsed(),
                approval_status=state['approval']['status'] if state['approval'] else None,
                approval_sha256=hashlib.sha256(state['approval']['approval_code'].encode()).hexdigest()
                    if state['approval'] else None,
                task_ids=[t['task_id'] for t in state['tasks']])
            self.phase += 1
            self.inflight = None
            self.complete = self.phase == 4
            return True


def read_events(path):
    path = Path(path)
    if not path.exists(): return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines(keepends=True)
            if line.endswith('\n')]


def watch_process(process, journal, listener_log, *, start, clock=None, pause=time.sleep):
    """No SQL while waiting: react only to the child log and monotonic cutoffs."""
    clock = clock or Clock()
    preview = confirmation = False
    seen = 0
    while process.poll() is None:
        elapsed = clock.monotonic()-start
        if elapsed >= 300:
            journal.record('deadline_stop', component='parent', stage='hard_deadline', elapsed=elapsed)
            process.terminate()
            return
        events = read_events(listener_log)
        for event in events[seen:]:
            if event['event'] == 'listener_ready':
                print(json.dumps({'stage':'READY', **{k:event[k] for k in
                    ('pid','elapsed','deadline_shanghai')}},ensure_ascii=False),flush=True)
            if event['event'] == 'step_sent':
                if event['phase'] == 2 and event['remaining'] >= 120: preview = True
                print(json.dumps({'stage':'sent', **{k:event[k] for k in
                    ('phase','text','elapsed','remaining','task_ids')}},ensure_ascii=False),flush=True)
            if event['event'] == 'admitted' and event['phase'] == 3: confirmation = True
        seen = len(events)
        if ((elapsed >= 180 and not preview) or (elapsed >= 240 and not confirmation)):
            journal.record('deadline_stop', component='parent', stage='preview_or_confirmation_cutoff', elapsed=elapsed)
            process.terminate()
            return
        if any(e['event'] in {'exception','trial_stopped'} for e in events):
            journal.record('listener_failed', component='parent', elapsed=elapsed)
            process.terminate()
            return
        pause(.2)


def file_sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def table_fingerprints(path):
    with closing(sqlite3.connect(Path(path).as_uri()+'?mode=ro',uri=True)) as d:
        d.execute('PRAGMA query_only=ON')
        return {t:sorted(hashlib.sha256(json.dumps(list(r),ensure_ascii=False,default=str).encode()).hexdigest()
                         for r in d.execute('SELECT * FROM "'+t+'"'))
                for t, in d.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def listener_worker(args):
    from runtime.conversation.wecom_dev import create_app, local_wecom_startup_config
    from wsgiref.simple_server import make_server
    from runtime.conversation.wecom_dev import QuietHandler
    journal = TrialJournal(args.audit_dir/'listener-events.jsonl')
    service = trial = None
    try:
        config = local_wecom_startup_config()
        journal.secrets = (config.corp_id, config.corp_secret, config.callback_token,
                           config.encoding_aes_key, *config.sender_users.keys())
        if len(config.sender_users)!=1 or set(config.sender_users.values())!={args.user}:
            raise ValueError('trial sender mapping must uniquely match CLI user')
        trial = TaskTrial(args.db,user_ref=args.user,sender_ref=next(iter(config.sender_users)),
            session_id=args.session,project_id=args.project,goal_id=args.goal,journal=journal,
            start_at=datetime.fromisoformat(args.start_at),start_monotonic=args.start_monotonic,
            expected_revision=args.expect_goal_revision)
        app,service=create_app(args.db,None,control_only=True,wecom_config=config,admission=trial)
        with make_server('127.0.0.1',8765,app,handler_class=QuietHandler) as server:
            server.timeout=.2
            service.start()
            journal.record('listener_ready',pid=os.getpid(),port=8765,elapsed=trial.elapsed(),
                deadline_shanghai=(trial.start_at+timedelta(seconds=300)).astimezone(ZoneInfo('Asia/Shanghai')).isoformat())
            while trial.tick() and not trial.complete:
                server.handle_request()
        return 0 if trial.complete else 1
    except BaseException as exc:
        journal.exception('listener','worker_main',exc)
        return 1
    finally:
        if service:
            try: service.stop()
            except BaseException as exc: journal.exception('listener','worker_shutdown',exc)
        journal.record('listener_finished',complete=bool(trial and trial.complete),pid=os.getpid())


def main(argv=None):
    parser=argparse.ArgumentParser(description='Explicit one-shot Task acceptance; disabled without enable flag')
    parser.add_argument('--enable-task-acceptance',action='store_true')
    for name in ('db','binding','audit-dir'): parser.add_argument('--'+name,type=Path,required=True)
    for name in ('user','session','project','goal'): parser.add_argument('--'+name,required=True)
    parser.add_argument('--expect-goal-revision',type=int,required=True)
    parser.add_argument('--worker',action='store_true',help=argparse.SUPPRESS)
    parser.add_argument('--start-at',help=argparse.SUPPRESS)
    parser.add_argument('--start-monotonic',type=float,help=argparse.SUPPRESS)
    args=parser.parse_args(argv)
    if not args.enable_task_acceptance: parser.error('trial disabled: explicit --enable-task-acceptance required')
    if not all(p.is_absolute() for p in (args.db,args.binding,args.audit_dir)):
        parser.error('absolute paths required')
    from runtime.cli.__main__ import windows_sid, binding
    if binding(args.binding,windows_sid())!=args.user: parser.error('CLI binding identity mismatch')
    if args.worker:
        if not args.start_at or args.start_monotonic is None: parser.error('worker requires parent start timestamp')
        return listener_worker(args)
    # A new directory is the run identity. Never resume an old window or delete it.
    args.audit_dir.mkdir(parents=True,exist_ok=False)
    journal=TrialJournal(args.audit_dir/'parent-events.jsonl')
    process=watchdog=None
    before=None
    result={'result':'BLOCKED','owner_phone_receipt':'REQUIRED','Task_creation_not_assumed':True}
    stage='preflight'
    try:
        state=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',
            "$ports=@(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue); "
            "$services=@(Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^python' -and "
            "$_.CommandLine -match '-m\\s+runtime\\.(conversation\\.wecom_dev|workflows|runner)' }); "
            "[PSCustomObject]@{ports=$ports.Count;services=$services.Count}|ConvertTo-Json -Compress"],
            capture_output=True,text=True,check=True)
        if any(json.loads(state.stdout).values()): raise ValueError('port or other Stephen service occupied')
        from runtime.database.connection import require_schema
        with closing(sqlite3.connect(args.db.as_uri()+'?mode=ro',uri=True)) as d:
            d.row_factory=sqlite3.Row
            d.execute('PRAGMA query_only=ON')
            require_schema(d)
            if d.execute('PRAGMA quick_check').fetchone()[0]!='ok' or d.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('database integrity failed')
            before=table_fingerprints(args.db)
            backup=args.audit_dir/'before-trial.sqlite3'
            with sqlite3.connect(backup) as target: d.backup(target)
        (args.audit_dir/'before-fingerprints.json').write_text(json.dumps(before),encoding='utf-8')
        start=time.monotonic()
        start_at=datetime.now(timezone.utc)
        command=[sys.executable,'-B','-m','runtime.release.task_acceptance','--enable-task-acceptance',
            '--worker','--db',str(args.db),'--binding',str(args.binding),'--audit-dir',str(args.audit_dir),
            '--user',args.user,'--session',args.session,'--project',args.project,'--goal',args.goal,
            '--expect-goal-revision',str(args.expect_goal_revision),
            '--start-at',start_at.isoformat(),'--start-monotonic',str(start)]
        env={k:v for k,v in os.environ.items() if not k.startswith(('STEPHEN_','OPENAI_','ANTHROPIC_'))}
        env.update(PYTHONIOENCODING='utf-8',PYTHONUNBUFFERED='1',PYTHONDONTWRITEBYTECODE='1')
        stage='listener_start'
        with (args.audit_dir/'listener.stdout.log').open('xb') as out,(args.audit_dir/'listener.stderr.log').open('xb') as err:
            process=subprocess.Popen(command,stdout=out,stderr=err,env=env,
                creationflags=subprocess.CREATE_NO_WINDOW,cwd=Path(__file__).resolve().parents[2])
        def hard_stop():
            if process.poll() is None:
                journal.record('deadline_stop',component='parent',stage='independent_watchdog',elapsed=time.monotonic()-start)
                process.terminate()
        watchdog=threading.Timer(max(.01,300-(time.monotonic()-start)),hard_stop)
        watchdog.daemon=True
        watchdog.start()
        journal.record('listener_started',pid=process.pid,start_at=start_at.isoformat(),
            hard_deadline=datetime.fromtimestamp(start_at.timestamp()+300,timezone.utc).isoformat(),
            command=command)
        stage='observe_listener'
        watch_process(process,journal,args.audit_dir/'listener-events.jsonl',start=start)
        process.wait(timeout=10)
        events=read_events(args.audit_dir/'listener-events.jsonl')
        complete=(any(e['event']=='listener_finished' and e['complete'] for e in events)
                  and not any(e['event'] in {'exception','trial_stopped'} for e in events))
        result.update(result='SERVER_COMPLETE_PENDING_OWNER_RECEIPT' if complete and process.returncode==0 else 'BLOCKED',
            exit_code=process.returncode,completed=complete,listener_events=len(events))
    except BaseException as exc:
        journal.exception('parent',stage,exc)
    finally:
        if process and process.poll() is None:
            process.terminate()
            try: process.wait(timeout=10)
            except BaseException as exc: journal.exception('parent','terminate_owned_listener',exc)
        if process: result.update(listener_pid=process.pid,listener_stopped=process.poll() is not None)
        if watchdog: watchdog.cancel()
        if before is not None:
            try:
                after=table_fingerprints(args.db)
                result['table_changes']={t:{'before':len(before[t]),'after':len(after[t])}
                    for t in before if before[t]!=after[t]}
                if set(result['table_changes'])-{'conversation_messages','wecom_deliveries',
                                                'natural_control_approvals','personal_goal_tasks'}:
                    result['result']='BLOCKED'
            except BaseException as exc:
                journal.exception('parent','postflight_sql',exc)
                result['result']='BLOCKED'
        try:
            ports=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',
                "[PSCustomObject]@{ports=@(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue).Count}|ConvertTo-Json -Compress"],
                capture_output=True,text=True,check=True)
            result['port_8765_released']=json.loads(ports.stdout)['ports']==0
            if not result['port_8765_released']: result['result']='BLOCKED'
        except BaseException as exc:
            journal.exception('parent','postflight_port',exc)
            result['result']='BLOCKED'
        (args.audit_dir/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(result,ensure_ascii=False),flush=True)
    return 0 if result['result']=='SERVER_COMPLETE_PENDING_OWNER_RECEIPT' else 1


if __name__=='__main__': sys.exit(main())
