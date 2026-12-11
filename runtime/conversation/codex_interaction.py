"""Shared, local language association over the existing Codex execution service."""
from dataclasses import replace
from datetime import datetime,timedelta,timezone
import hashlib
import json
from pathlib import Path
import re
from uuid import uuid4

from runtime.cli.state import control_revision
from runtime.conversation.control_approval import ControlApproval
from runtime.conversation.intent_routing import discussion_request
from runtime.conversation.scope_intent import project_labels
from runtime.conversation.task_dialogue import TaskDialogue
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.harness.service import TaskResult
from runtime.router.task_execution import PREFIX,_git,_check_filters,_relative


def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()


class NaturalCodexInteraction:
    def __init__(self,store,service=None,plans=None,orchestration=None):
        self.store,self.db,self.service,self.plans=store,store.db,service,plans
        self.orchestration=orchestration

    def _latest(self,session,user):
        rows=self.db.execute('SELECT m.response_json FROM conversation_messages m JOIN conversation_sessions s '
            'ON s.channel=m.channel AND s.sender_ref=m.sender_ref AND s.conversation_ref=m.conversation_ref '
            "WHERE s.harness_session_ref=? AND s.user_ref=? AND m.status='completed' ORDER BY m.rowid DESC LIMIT 10",(session,user))
        for row in rows:
            data=json.loads(row[0]);context=data.get('execution_context')
            if context is not None and context.get('kind')!='agent_decision':return context
            if data.get('task_draft') or re.search(r'确认操作 [0-9a-f]{8}',data.get('text','')):
                return None  # A newer, explicit non-Codex preview owns its confirmation.
        return None

    def _response(self,text,context=None,waiting=True):
        return TaskResult(str(uuid4()),'waiting_input' if waiting else 'completed',text,execution_context=context)

    def _context(self,user,kind,**data):
        project=self.store.current(user)
        return dict(kind=kind,project_id=project.project_id if project else None,
                    state=control_revision(self.db,user),expires_at=(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat(),**data)

    def _tasks(self,user):
        project=self.store.current(user)
        if not project:return []
        goals=GoalStore(self.db,project.project_id);tasks=GoalTaskStore(self.db,goals)
        return [t for g in goals.list(user) if g.status=='confirmed' and not goals.is_completed(g.goal_id)
                for t in tasks.list_for_goal(user,g.goal_id[:8]) if t.status in ('planned','in_progress','blocked')]

    def remember_detail(self,session,user,text,result):
        match=re.fullmatch(r'目标任务详情\s*([0-9a-fA-F]{8})',text.strip())
        if self.service and match and result.state=='completed':
            matches=[t for t in self._tasks(user) if t.task_id.startswith(match[1].lower())]
            if len(matches)==1:return replace(result,execution_context=self._context(user,'selected',task_id=matches[0].task_id))
        return result

    def _plan(self,user,task):
        project=self.store.current(user)
        plan=self.plans(user,project.project_id,task.task_id) if callable(self.plans) else None
        if not isinstance(plan,dict) or set(plan)!={'repository','worktree','files','tests','timeout'}:
            raise ValueError('missing_plan')
        return plan

    def _receipt(self,session,user,digest,command_hash):
        rows=self.db.execute('SELECT m.message_id,m.channel,m.response_json FROM conversation_messages m '
            'JOIN conversation_sessions s ON s.channel=m.channel AND s.sender_ref=m.sender_ref AND s.conversation_ref=m.conversation_ref '
            "WHERE s.harness_session_ref=? AND s.user_ref=? AND m.status='completed' ORDER BY m.rowid DESC LIMIT 20",(session,user))
        for row in rows:
            ctx=json.loads(row['response_json']).get('execution_context') or {}
            if (ctx.get('kind')=='preview' and ctx.get('approval_hash')==digest
                    and ctx.get('command_hash')==command_hash):
                delivery=self.db.execute('SELECT status FROM wecom_deliveries WHERE message_id=?',(row['message_id'],)).fetchone()
                return row['channel']!='wecom' or bool(delivery and delivery[0]=='sent')
        return False

    def _conflict(self,session,user,row):
        if getattr(self,'pending_guard',None) and self.pending_guard(session,user):return True
        draft=TaskDialogue(self.store)._latest(session,user)
        return bool(draft and draft.get('status')=='ready' and
                    datetime.now(timezone.utc)<datetime.fromisoformat(draft['expires_at']) and
                    (not row or draft.get('command')!=row['command']))

    def _preview(self,session,user,task):
        row=self.db.execute("SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=? AND status='pending'",(session,user)).fetchone()
        if ((row and not row['command'].startswith(PREFIX) and datetime.now(timezone.utc)<datetime.fromisoformat(row['expires_at']))
                or self._conflict(session,user,row)):
            return self._response('本会话还有其他待确认操作。请先明确处理原操作，本次没有替换审批，也没有启动执行。',self._context(user,'conflict'))
        plan=self._plan(user,task)
        if row and row['command'].startswith(PREFIX) and json.loads(row['command'][len(PREFIX):])['task_id']!=task.task_id:
            return self._response('本会话已有另一项待确认执行。请先明确处理原操作；本次没有替换目标或消费审批。',self._context(user,'conflict'))
        project=self.store.current(user);root=Path(plan['repository'])
        _check_filters(root)
        included=set(_git(root,'ls-tree','-r','--name-only','-z','HEAD').decode().split('\0'))
        missing=[_relative(f) for f in plan['files'] if f not in included and (root/_relative(f)).exists()]
        if missing:
            return self._response('文件 '+ '、'.join(missing)+' 只在原目录存在，未纳入已审核基线 Commit，不会自动复制。请先明确隔离输入方案；本次未生成执行审批。')
        result=self.service.preview(user,session,task.task_id,**plan)
        approval=self.db.execute('SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=?',(session,user)).fetchone()
        ctx=self._context(user,'preview',task_id=task.task_id,plan_hash=_hash(plan),approval_hash=_hash(approval['approval_code']),command_hash=_hash(approval['command']))
        ctx['expires_at']=approval['expires_at']
        if row and row['approval_code']==approval['approval_code']:
            ctx['kind']='repeat'
            return self._response('同一执行计划已有待确认预览，请查看原消息。原审批和期限保持不变；可在本会话回复“确认”或“取消”，不会重复启动。',ctx)
        changed=[f for f in _git(root,'diff','--no-ext-diff','--no-textconv','--name-only','-z','HEAD').decode().split('\0') if f]
        untracked=[f for f in _git(root,'ls-files','--others','--exclude-standard','-z').decode().split('\0') if f]
        goal=GoalStore(self.db,project.project_id).get(user,task.goal_id[:8])
        text=('模拟执行预览｜目标：'+goal.title+'\n'+result['text'].replace('隔离工作目录：','Worktree：')+
              '\n原仓库已修改：'+('、'.join(changed) or '无')+
              '\n原仓库未跟踪：'+('、'.join(untracked) or '无')+
              '\nWorktree 完整基线文件：'+('、'.join(sorted(included-{''})) or '无')+
              '\n实际纳入 Commit 的目标文件：'+('、'.join(f for f in plan['files'] if f in included) or '无')+
              '\n不在 Commit 中的新增目标：'+('、'.join(f for f in plan['files'] if f not in included) or '无')+
              '\n原未提交内容不会自动带入 Worktree。本轮只使用 Mock Executor，不调用真实 Codex；结果仍需人工验收。'+
              ('确认后后台执行，并向本会话返回一次结果；停止指令只请求停止，不代表已停止。' if self.orchestration else ''))
        if len(text.encode('utf-8'))>2048:
            ctx['kind']='invalid'
            return self._response('执行预览过长，无法保证在两种入口完整展示。请缩小计划范围后重新预览；本次未启动，也不能确认这份截断预览。',ctx)
        return self._response(text.replace('UNKNOWN','未知').replace('workspace-write','隔离工作目录可写'),ctx)

    def _result_for(self,user,task):
        project=self.store.current(user)
        row=self.db.execute('SELECT x.* FROM codex_executions x JOIN agent_handoffs h ON h.handoff_id=x.handoff_id '
            'WHERE x.user_ref=? AND x.project_id=? AND h.task_id=? ORDER BY x.started_at DESC LIMIT 1',(user,project.project_id,task.task_id)).fetchone()
        if not row:return self._response('这个任务还没有执行结果。')
        db_path=Path(self.db.execute('PRAGMA database_list').fetchone()['file'])
        path=db_path.parent/'codex-deliveries'/row['handoff_id']/'result.json'
        evidence=self.db.execute('SELECT source_ref FROM goal_progress_evidence WHERE user_ref=? AND goal_id=? ORDER BY rowid DESC',(user,task.goal_id)).fetchall()
        sources=[json.loads(e[0]) for e in evidence if e[0] and e[0].startswith('{')]
        source=next((s for s in sources if s.get('execution_id')==row['execution_id'] and s.get('task_id')==task.task_id),None)
        from runtime.router.codex_cli import _redirected
        if not source or not path.is_file() or _redirected(path) or _redirected(path.parent) or hashlib.sha256(path.read_bytes()).hexdigest()!=source.get('result_sha256'):
            return self._response('执行记录存在，但结果文件缺失或变化，状态需要人工核查；不会自动重试。')
        result=json.loads(path.read_text(encoding='utf-8'))
        return self._response('模拟执行结果，待人工验收：\n'+result['summary'],self._context(user,'result',task_id=task.task_id,
            execution_id=row['execution_id'],evidence_id=result['evidence_id']),False)

    def resolve(self,session,user,text,*,decided=False):
        ctx=self._latest(session,user)
        if self.orchestration:
            management=self._manage(session,user,text,ctx)
            if management is not None:return management
        row=self.db.execute("SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=? AND status='pending'",(session,user)).fetchone()
        confirmation=re.fullmatch(r'确认|确认操作\s*([0-9a-fA-F]{8})',text)
        query=text in ('查看当前执行审批','当前执行审批','查看执行预览','查看执行结果','执行结果','看看执行结果')
        request=(not discussion_request(text) and not re.search(r'不要|先别|暂不|能否|是否|[？?]',text) and bool(re.fullmatch(
            r'(?:请|帮我|现在|接下来|麻烦)?\s*(?:执行|运行|开始处理|让\s*Codex\s*(?:开始)?\s*处理)\s*.*(?:任务|Task)(?:吧)?',text,re.I)))
        if self.orchestration:request=decided
        choosing=bool(ctx and ctx['kind']=='choosing' and (text in [x['title'] for x in ctx['candidates']] or re.fullmatch(r'(?:第)?[一二三四五六七八九十1-9](?:个)?',text)))
        exec_pending=bool(row and row['command'].startswith(PREFIX))
        if exec_pending and TaskDialogue._request(text) and (
                not self.orchestration or decided or TaskDialogue.explicit_request(text)):
            return self._response('本会话已有待确认的执行操作。请先明确取消或继续原执行，本次没有用任务创建替换执行审批。',self._context(user,'conflict'))
        if text=='取消这次待确认操作':text='取消'
        if confirmation or text=='取消':
            if not exec_pending:
                if ctx and ctx['kind'] in ('conflict','choosing','preview','repeat','result','cancelled'):
                    return self._response('当前没有唯一有效的本次执行审批；原来的其他操作保持不变，请明确要处理哪一项。')
                return None
            if not self.service:return self._response('当前入口未启用模拟执行服务，执行审批未消费，也没有启动 Codex。')
            if text=='取消':
                ControlApproval(self.db).cancel(session,user)
                return self._response('已取消本次执行审批，没有启动 Codex，任务与其他操作保持不变。',
                    self._context(user,'cancelled',task_id=ctx.get('task_id') if ctx else None),False)
            project=self.store.current(user)
            if not ControlApproval(self.db).pending(session,user,row['command'],project.project_id if project else None):
                return self._response('审批已过期或项目、目标、任务状态发生变化，请重新核对预览；本次未执行。')
            if self._conflict(session,user,row) or not ctx or ctx['kind'] not in ('preview','repeat'):
                return self._response('无法唯一确定待确认操作。请明确选择并查看当前执行预览；本次未消费审批。')
            try:
                bound=json.loads(row['command'][len(PREFIX):])
                if (ctx['task_id']!=bound['task_id'] or ctx.get('approval_hash')!=_hash(row['approval_code'])
                        or ctx.get('command_hash')!=_hash(row['command'])):
                    return self._response('当前预览与执行审批的任务或版本发生变化，请重新核对；本次未执行。')
                task=next(t for t in self._tasks(user) if t.task_id==ctx['task_id'])
                if _hash(self._plan(user,task))!=ctx['plan_hash']:return self._response('执行计划发生变化，旧审批不能继续，请重新核对预览。')
                if not self._receipt(session,user,_hash(row['approval_code']),_hash(row['command'])):return self._response('无法核实原执行预览已送达，不启动执行、不补发；请先取消再重新预览。')
                if self.db.in_transaction:return self._response('当前入口事务尚未结束，未消费执行审批或启动进程。')
                if self.orchestration:
                    if not getattr(self.orchestration, 'execution_enabled', True):
                        approved, error = ControlApproval(self.db).claim(session, user, row['approval_code'])
                        if not approved:
                            return self._response('审批已过期或状态已变化；本次未启动 Codex。')
                        return self._response('计划已批准并记录；本阶段不启动 Codex、不创建 Worktree，也不修改项目文件。',
                            self._context(user, 'approved', task_id=task.task_id), False)
                    try:
                        job=self.orchestration.submit(user,session,row['approval_code'])
                    except Exception:
                        # Inspect the original durable reservation, never call submit again.
                        job=self.orchestration.submission_status(user,session,row['approval_code'])
                    notice=('执行已预留，但启动或执行状态未知。不会自动重放，请先核查。' if job['phase']=='unknown' else
                            '已确认本次计划，已提交后台执行。可询问进度或说“停止当前任务”。任务与目标仍待人工验收。')
                    return self._response(notice,
                        self._context(user,'submitted',task_id=task.task_id,execution_id=job['execution_id']),False)
                result=self.service.confirm(user,session,confirmation[1])
                label='模拟执行已返回，结果待人工核验：' if result['status']=='returned' else '模拟执行未成功完成，请人工核查：'
                return self._response(label+'\n'+result['summary'],self._context(user,'result',task_id=task.task_id,
                    execution_id=result['execution_id'],evidence_id=result['evidence_id']),False)
            except (ValueError,StopIteration,OSError,TypeError):return self._response('执行计划、范围或状态已变化，或执行结果待核查；本次不自动重试，请查询结果。')
        if not(request or choosing or query):return None
        if not self.store.current(user):return self._response('请先进入对应项目并确认切换，再选择任务；本次没有启动执行。')
        if not self.service:return self._response('当前入口尚未配置模拟执行服务和已审核计划，不会启动本机 Codex。')
        tasks=self._tasks(user);project=self.store.current(user)
        named_projects=[p for p in self.store.projects(user) if p.status=='active' and any(label and label in text for label in project_labels(p))]
        if any(p.project_id!=project.project_id for p in named_projects):
            return self._response('请求涉及其他项目，请先明确切换项目并确认，再提出任务执行；本次未生成执行审批。')
        if choosing and (ctx['project_id']!=project.project_id or ctx['state']!=control_revision(self.db,user) or datetime.now(timezone.utc)>=datetime.fromisoformat(ctx['expires_at'])):
            return self._response('项目或候选任务状态发生变化，原选择已失效，请重新说明要执行哪个任务。')
        named=[t for t in tasks if t.title in text]
        if (request and not named and ctx and ctx.get('task_id') and
                (ctx.get('project_id')!=project.project_id or (ctx['kind']=='selected' and ctx['state']!=control_revision(self.db,user)))):
            return self._response('原任务上下文或项目发生变化，请明确当前项目的任务名称后重新预览。')
        if choosing and not named:
            chars='一二三四五六七八九十';value=text.removeprefix('第').removesuffix('个')
            index=int(value)-1 if value.isdigit() else chars.index(value)
            named=[t for t in tasks if index<len(ctx['candidates']) and t.task_id==ctx['candidates'][index]['task_id']]
        if not named and ctx and ctx.get('project_id')==project.project_id and ctx.get('task_id'):
            named=[t for t in tasks if t.task_id==ctx['task_id']]
        if not named and ctx is None:
            draft=TaskDialogue(self.store)._latest(session,user)
            if (draft and draft.get('status')=='created' and draft.get('project_id')==project.project_id
                    and datetime.now(timezone.utc)<datetime.fromisoformat(draft['expires_at'])):
                criteria=f'范围：{draft["scope"]}；验收：{draft["criteria"]}'
                referenced=[t for t in tasks if t.goal_id==draft['goal_id'] and t.title==draft['title'] and t.success_criteria==criteria]
                if len(referenced)==1:named=referenced
        matches=named or tasks
        if len(matches)!=1:
            if not matches:return self._response('当前项目没有可选择的已确认目标下任务，请先核对任务。')
            goals=GoalStore(self.db,project.project_id)
            return self._response('你想执行哪个任务？请告诉我名称或序号：\n'+'\n'.join(f'{i+1}. {t.title}（目标：{goals.get(user,t.goal_id[:8]).title}）' for i,t in enumerate(matches)),
                self._context(user,'choosing',candidates=[dict(task_id=t.task_id,title=t.title) for t in matches]))
        task=matches[0]
        try:
            if query:
                if text in ('查看当前执行审批','当前执行审批','查看执行预览'):
                    if exec_pending and not ControlApproval(self.db).pending(session,user,row['command'],project.project_id):
                        return self._response('当前执行审批已过期或状态发生变化，不能继续执行；请重新核对预览。')
                    if exec_pending and ctx and ctx.get('plan_hash')!=_hash(self._plan(user,task)):
                        return self._response('执行计划发生变化，当前审批不可继续，请重新核对预览。')
                    return self._response('当前执行审批'+('待确认：'+task.title+'。请核对原预览后在本会话确认或取消。' if exec_pending else '：没有待确认的执行操作。'))
                return self._result_for(user,task)
            return self._preview(session,user,task)
        except (ValueError,OSError,TypeError,KeyError):
            return self._response('执行计划缺失、范围或状态发生变化。请提供已审核的目录、基线、文件范围和测试计划；本次未启动。')

    def _manage(self,session,user,text,ctx):
        queries={'现在做到哪里了？','现在做到哪里了','测试完成了吗？','测试完成了吗','当前任务有什么问题？',
                 '当前任务有什么问题','查看执行结果','执行结果','看看执行结果'}
        stop=text in {'停止当前任务','停止当前执行'}
        handoff=text=='取消当前委派'
        if not (text in queries or stop or handoff or (text=='确认' and ctx and ctx.get('kind') in {'submitted','running'})):
            return None
        if handoff and ctx and ctx.get('kind') in {'preview','repeat','cancelled'} and ctx.get('task_id'):
            if ctx['kind'] in {'preview','repeat'}:
                return self._response('当前还有待确认的执行计划。请先明确取消这次待确认操作，再单独处理委派；本次没有终止进程或取消委派。',ctx)
            project=self.store.current(user)
            rows=self.db.execute("SELECT h.handoff_id FROM agent_handoffs h WHERE h.user_ref=? AND h.project_id=? "
                "AND h.task_id=? AND h.status IN ('pending','ready','needs_verification') "
                'AND NOT EXISTS (SELECT 1 FROM codex_executions x WHERE x.handoff_id=h.handoff_id)',
                (user,project.project_id if project else None,ctx['task_id'])).fetchall()
            if len(rows)==1:
                return self._response('取消委派需要单独确认。',dict(kind='cancel_handoff',command='取消任务委派 '+rows[0][0][:8]))
        if not ctx or ctx.get('kind') not in {'submitted','running'} or not ctx.get('execution_id'):
            return self._response('本会话没有可核实的当前执行。请先明确任务，本次没有停止或执行其他会话的操作。')
        ctx=dict(ctx,kind='running')
        try:
            state=self.orchestration.get_status(user,session,ctx['execution_id'])
            if handoff:
                if state['phase'] in {'starting','running','verifying'}:
                    return self._response('执行仍在进行，取消委派不会终止进程。请先说“停止当前任务”，核实停止后再处理委派。',ctx)
                if state['phase']=='unknown':
                    return self._response('实际进程状态未知，不能用取消委派代替停止核查。请人工核对现场，本次没有更改委派。',ctx)
                record=self.db.execute('SELECT handoff_id FROM codex_executions WHERE execution_id=? AND user_ref=?',
                    (ctx['execution_id'],user)).fetchone()
                # Route back through ScopeGateway's original preview/claim, never call Router.cancel here.
                return self._response('取消委派需要单独确认。',dict(kind='cancel_handoff',command='取消任务委派 '+record[0][:8]))
            if stop:
                state=self.orchestration.stop(user,session,ctx['execution_id'])
            labels={'starting':'准备启动','running':'正在执行','verifying':'正在独立验证','returned':'已返回，待人工验收',
                    'failed':'执行或独立测试失败','timeout':'超时','cancelled':'已核实停止','unknown':'状态未知，不能自动重放'}
            text=('已请求停止，需核实实际进程状态。\n' if stop else '')+'执行状态：'+labels.get(state['phase'],'待核查')
            if state['phase'] not in {'starting','running','verifying'}:
                result=self.orchestration.collect_result(user,session,ctx['execution_id'])
                if result:text+='\n'+result['summary']
            return self._response(text,ctx,False)
        except (ValueError,OSError,KeyError):
            return self._response('无法核实当前执行或资料已变化，状态未知；不会自动恢复、补发或重放。',ctx)
