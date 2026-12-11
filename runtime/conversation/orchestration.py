"""Channel lifetime and return delivery over the main Harness and Codex service.

Explicit assembly. No implicit database, provider, grants or recovery.
The caller owns this runtime for the lifetime of its CLI session/callback worker.
"""
from contextlib import closing
from copy import copy
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import logging
import re
import threading
from uuid import NAMESPACE_URL, uuid5

from runtime.conversation.business import business_gateway
from runtime.conversation.contracts import ConversationResponse
from runtime.conversation.gateway import current_turn, decision_session
from runtime.goals.execution import execution_scope
from runtime.harness.llm_client import LLMClient, LLMClientError, OpenAICompatibleProvider, ProxyCallCountConfig
from runtime.scope.conversation_budget import ConversationBudget
from runtime.conversation.wecom_callback import WeComDeliveryStore
from runtime.database.connection import connect
from runtime.harness.store import HarnessStore
from runtime.harness.service import TaskResult
from runtime.router.orchestration import CodexOrchestrationService
from runtime.scope.store import ScopeStore


class ChannelOrchestrationRuntime:
    def __init__(self, database_path, executor, agent_factory, plans, *, canary_batch_id=None, execution_enabled=True, mock_plan_preview=False):
        self.service = CodexOrchestrationService(database_path, executor, execution_enabled=execution_enabled)
        self.agent_factory, self.plans = agent_factory, plans
        if mock_plan_preview and (execution_enabled or not canary_batch_id):
            raise ValueError("Mock plan preview requires execution disabled and an explicit batch")
        self.canary_batch_id = canary_batch_id
        self.mock_plan_preview = mock_plan_preview
        self.deliveries = WeComDeliveryStore(database_path)
        self.channels = {}
        self.closed = False
        self.lock = threading.RLock()
        self.return_worker = ThreadPoolExecutor(max_workers=1,thread_name_prefix='codex-result')

    def register_channel(self, channel, send):
        if channel not in {'cli','wecom'} or not callable(send):
            raise ValueError('explicit supported result channel required')
        self.channels[channel] = send

    def gateway(self, db, adapters, *, user_ref):
        if self.closed or not user_ref:
            raise ValueError('active channel lifetime and identity required')
        file = db.execute('PRAGMA database_list').fetchone()['file']
        from pathlib import Path
        if Path(file).resolve() != self.service.path.resolve():
            raise ValueError('channel and worker databases differ')
        gateway = business_gateway(db, adapters, user_ref=user_ref, agent=self.agent_factory(db),
            codex_executor=self.service.executor, codex_plans=self.plans, codex_orchestration=self.service,
            build_decision_agent=lambda main: self._decision_agent(db, adapters, user_ref, main))
        gateway.orchestration_runtime = self
        return gateway

    def _decision_agent(self, db, adapters, user_ref, main):
        planner = main.harness.planner
        from runtime.harness.planner import LLMPlanner, PlanValidationError
        budgeted = isinstance(getattr(planner, 'model', None), LLMClient)
        real_bound = (budgeted and isinstance(planner.model.provider, OpenAICompatibleProvider)
                      and planner.model.provider.conversation_config is not None)
        if (not isinstance(planner,LLMPlanner) or main.harness.store is None or main.harness.store.db is not db
                or main.harness._user_ref != user_ref or not main.harness.agent_decisions
                or not (getattr(planner.model,'is_mock',False) or real_bound)
                or not planner.agent_decisions or planner.fallback_model is not None
                or planner.fallback is not None or planner.independent_response_model is not None
                or planner.response_model is not planner.model):
            raise ValueError('Phase 2 requires the existing main planner with explicit Mock models')
        if budgeted:
            provider = planner.model.provider
            if (not (real_bound or getattr(provider, 'is_mock', False))
                    or isinstance(provider, OpenAICompatibleProvider) and not real_bound
                    or planner.planning_route is not None or planner.response_route is not None):
                raise ValueError('budgeted conversation requires one explicit Fake provider and no alternate route')
        runtime = self
        preview = None
        counted_proxy = real_bound and type(planner.model.provider.conversation_config) is ProxyCallCountConfig
        from runtime.credentials.local_proxy import PROXY_ENDPOINT
        deepseek_preview = (runtime.mock_plan_preview and real_bound
                            and planner.model.provider_id == 'deepseek')
        model_plan_preview = deepseek_preview or counted_proxy and planner.model.provider.endpoint == PROXY_ENDPOINT
        if counted_proxy and not runtime.mock_plan_preview:
            raise ValueError('call-count CLIProxyAPI route requires plan-only mode')
        if runtime.mock_plan_preview:
            if (not budgeted or {adapter.channel for adapter in adapters} != {'cli'}
                    or real_bound and not (counted_proxy or deepseek_preview)):
                raise ValueError('plan preview requires a budgeted CLI model without execution')
            from runtime.conversation.plan_preview import DEVELOPMENT_PLAN_SECTIONS, PlanPreview
            preview = PlanPreview(db, planner.model, runtime.canary_batch_id)

        class ScopedDecision:
            def child(self,session,user):
                project = ScopeStore(db).current(user)
                return decision_session(session,user,project.project_id if project else None)

            def has_pending(self,session,user):
                from datetime import datetime,timezone
                return bool(db.execute("SELECT 1 FROM approval_requests WHERE user_id=? AND session_id=? "
                    "AND status='pending' AND expires_at>?",(user,self.child(session,user),datetime.now(timezone.utc).isoformat())).fetchone())

            def control(self,session,user,text):
                if preview:
                    result = preview.control(session, user, text, self.interactive)
                    if result is not None:
                        return result
                if text not in {'确认','取消'} or not self.has_pending(session,user):return None
                from runtime.conversation.control_approval import ControlApproval
                from runtime.conversation.task_dialogue import TaskDialogue
                from datetime import datetime,timezone
                row=db.execute("SELECT * FROM natural_control_approvals WHERE user_ref=? AND session_id=? AND status='pending'",(user,session)).fetchone()
                draft=TaskDialogue(ScopeStore(db))._latest(session,user)
                if (row and ControlApproval(db).pending(session,user,row['command'],row['project_id'])) or (
                        draft and draft.get('status')=='ready' and datetime.now(timezone.utc)<datetime.fromisoformat(draft['expires_at'])):
                    return TaskResult(uuid5(NAMESPACE_URL,session+text).hex,'waiting_input',
                        '当前有多项待确认操作，请明确要处理哪一项。本次没有消费审批或执行。')
                return main.interactive(self.child(session,user),user,text)

            def interactive(self, session, user, text, *, revision=None, project_data='available'):
                main.harness.turns(session, user)  # original authenticated conversation
                explicit_preview = preview and re.fullmatch(r'计划预览[：:](.*)', text.strip(), re.DOTALL)
                if explicit_preview:
                    text = explicit_preview[1].strip()
                    if not text:
                        return preview.result('请在“计划预览：”后填写开发需求。', 'waiting_input')
                project = ScopeStore(db).current(user)
                def require_authorization():
                    current=ScopeStore(db).current(user)
                    if ((current.project_id if current else None)!=(project.project_id if project else None)
                            or project and not ScopeStore(db).model_access_active(
                                user,project.project_id,project_model_identity(planner.model))):
                        raise PlanValidationError('current project model authorization required')
                from runtime.scope.responder import project_model_identity
                def blocked():
                    return TaskResult(uuid5(NAMESPACE_URL,session+text).hex,'blocked',
                        '当前项目问答授权已失效或作用域已变化，本次没有继续规划、回答或启动执行。')
                try:
                    require_authorization()
                except PlanValidationError:
                    return blocked()
                child = self.child(session,user)
                store = HarnessStore(db)
                if store.session(child) is None:
                    store.create_session(child,user)
                from runtime.conversation.context_access import ConversationAccess
                # The parent channel session owns consent. Child sessions only partition
                # Harness state; they cannot create or extend a context Grant.
                def authorized_context(context):
                    require_authorization()
                    if project_data != 'available':
                        return replace(context, session_context=(), omitted_session_turns=0,
                                       capability_context=(), tool_results=(), project_context=None)
                    active = ConversationAccess(db).active(user,session,
                        project.project_id if project else None,planner.model)
                    if not active:
                        context = replace(context,session_context=(),omitted_session_turns=0)
                    from runtime.scope.responder import project_model_identity
                    if project and ScopeStore(db).model_access_active(user,project.project_id,project_model_identity(planner.model)):
                        from runtime.scope.context import ProjectContextBuilder
                        from runtime.memory.service import _SENSITIVE
                        snapshot = ProjectContextBuilder(ScopeStore(db)).build(user,project.project_id,text)
                        if snapshot.get('critical_omission'):
                            raise ValueError('project context incomplete')
                        snapshot['scope'].pop('user_ref',None)
                        for goal in snapshot['goals']:
                            goal['evidence'] = [e for e in goal['evidence'] if e['valid'] and not e['disputed']]
                            for task in goal['tasks']:
                                task['evidence'] = [e for e in task['evidence'] if e['valid'] and not e['disputed']]
                                if task.get('evidence_disputed'):task['status']='needs_verification'
                        if _SENSITIVE.search(json.dumps(snapshot,ensure_ascii=False)):
                            raise ValueError('sensitive project context')
                        if preview:
                            snapshot['read_only_files'] = files
                        context = replace(context,project_context=snapshot)
                    return context
                files = []
                if preview and deepseek_preview and project is None and explicit_preview:
                    return preview.result('请先选择有已授权源码的项目。', 'blocked')
                if preview and (project is not None or not deepseek_preview) and not preview.admitted_project(user, project):
                    return blocked()
                if preview and project_data == 'available' and project is not None and (files := preview.read_context(user, project)) is None:
                    return TaskResult(uuid5(NAMESPACE_URL,session+text).hex,'blocked',
                                      '项目没有可用的明确只读目录映射。')
                # Keep the entry's live sessions, but this authorization belongs to one turn.
                turn_agent = copy(main)
                turn_agent.harness = turn_agent if main.harness is main else copy(main.harness)
                turn_agent.harness.context_filter = authorized_context
                sections = None
                try:
                    require_authorization()
                    if project_data == 'available' and ConversationAccess(db).active(user,session,project.project_id if project else None,planner.model):
                        turn_agent.harness.restore_dialogue(child,user)
                    if budgeted:
                        turn = current_turn.get()
                        if not turn or (turn.user_ref, turn.session_id) != (user, session):
                            return blocked()
                        control = ConversationBudget(db, turn=turn, session_id=child,
                            project_id=project.project_id if project else None, model=planner.model,
                            batch_id=runtime.canary_batch_id)
                        with execution_scope(control, None, None, lambda: datetime.now(timezone.utc)):
                            if explicit_preview:
                                result = turn_agent.interactive(child, user, text, plan_only=True)
                            else:
                                result = turn_agent.interactive(child,user,text)
                            if (model_plan_preview and project_data != 'none' and not control.denied and not control.proxy_failure
                                    and (result.execution_context or {}).get('decision') == 'codex'):
                                require_authorization()
                                if project_data == 'on_plan':
                                    # An ordinary turn after switching back to the project model sends
                                    # no project data until the existing planner identifies a code request.
                                    files = preview.read_context(user, project)
                                if not preview.accepts_request(text) or not files:
                                    return preview.result('需要不含敏感信息的简短需求和可用的授权源码样本，未创建审批。', 'waiting_input')
                                try:
                                    raw = planner.draft_development_plan(text, files, DEVELOPMENT_PLAN_SECTIONS)
                                    sections = preview.model_sections(raw, files)
                                except (LLMClientError, PlanValidationError):
                                    pass  # Use the existing budget and provider refusal messages below.
                                if sections is None and not control.denied and not control.proxy_failure:
                                    return preview.result('计划正文无法核验，未创建审批。', 'waiting_input')
                        if control.denied:
                            return TaskResult(result.task_id, 'blocked',
                                '当前模型授权、费用上界或对话预算不允许继续。本次未启动未获准的模型调用。')
                        if control.proxy_failure:
                            message = {
                                'quota': '上游额度不足或要求付费（HTTP 402）',
                                'rate_limit': '上游请求限流（HTTP 429）',
                                'timeout': '上游请求超时',
                                'unverified_reply': '上游模型或 Usage 无法核验',
                            }.get(control.proxy_failure, '上游模型请求失败')
                            return TaskResult(result.task_id, 'blocked', message + '。未自动重试或切换渠道。')
                    else:
                        result = turn_agent.interactive(child,user,text)
                    require_authorization()
                    if preview and (result.execution_context or {}).get('decision') == 'codex':
                        if project_data == 'none':
                            return preview.result('开发计划使用已登记的规划模型。请切回 CLIProxyAPI 后再发送开发需求。', 'waiting_input')
                        return preview.create(session, user, project, text, files, revision, sections=sections)
                    return result
                except PlanValidationError:
                    return blocked()

        return ScopedDecision()

    def after_reply(self, gateway, channel, payload, response):
        """Bind only a persisted, acknowledged submit response to its real recipient."""
        context = response.execution_context or {}
        if context.get('kind') != 'submitted':
            return
        message = gateway.adapters[channel].normalize(payload)
        user = gateway.adapters[channel].authenticate(message)
        with closing(connect(self.service.path)) as db:
            row = db.execute('SELECT m.response_json,s.harness_session_ref FROM conversation_messages m '
                'JOIN conversation_sessions s ON s.channel=m.channel AND s.sender_ref=m.sender_ref '
                'AND s.conversation_ref=m.conversation_ref WHERE m.channel=? AND m.message_id=? '
                "AND m.sender_ref=? AND m.status='completed' AND s.user_ref=?",
                (channel,message.message_id,message.sender_ref,user)).fetchone()
            if not row or json.loads(row['response_json']).get('execution_context') != context:
                raise ValueError('result return requires original persisted response')
            if channel == 'wecom':
                sent = db.execute('SELECT status FROM wecom_deliveries WHERE message_id=?',(message.message_id,)).fetchone()
                if not sent or sent[0] != 'sent':
                    return
            session = row['harness_session_ref']
        execution = context['execution_id']
        self.service.get_status(user,session,execution)
        recipient = [channel,message.sender_ref,message.conversation_ref,user,session,execution]
        digest = hashlib.sha256(json.dumps(recipient).encode()).hexdigest()
        key = 'codex-result-'+execution
        if not self.deliveries.claim_result(execution,channel+':'+message.sender_ref,digest):
            return

        def deliver():
            try:
                if self.closed or channel not in self.channels:
                    self.deliveries.mark_unknown(key)
                    return
                status = self.service.get_status(user,session,execution)
                try:
                    result = self.service.collect_result(user,session,execution)
                except (ValueError,OSError):
                    result = None
                    status = dict(status,phase='unknown')
                labels = {'returned':'执行已返回','failed':'执行或验证失败','cancelled':'已核实停止',
                          'timeout':'执行超时','unknown':'执行状态未知，不会自动重放'}
                text = labels.get(status['phase'],'执行状态待核查')+'。\n'
                if result:
                    text += result['summary']+'\n修改文件：'+('、'.join(f['path'] for f in result['files']) or '无')
                    text += '\n独立测试：'+('；'.join(str(t['command'][-1])+'（退出码 '+str(t['exit_code'])+'）'
                                               for t in result['tests']) or '没有完整测试结果')
                else:
                    text += '交付证据缺失或未通过完整性核验，不能宣布成功。'
                text += '\n交付材料与证据仍待人工验收，任务和目标未自动完成。'
                if status['phase']=='failed':
                    text += '请先核对保存的失败日志；修复需要重新核对计划并单独授权，不自动重试。'
                if not self.deliveries.mark_sending(key):
                    return
                self.channels[channel](message.conversation_ref,text)
                self.deliveries.mark_sent(key)
            except Exception:
                logging.getLogger(__name__).error('execution receipt delivery uncertain; no replay',exc_info=False)
                self.deliveries.mark_unknown(key,stage='other',category='other')

        if not self.service.on_completion(user,session,execution,lambda:self.return_worker.submit(deliver)):
            self.deliveries.mark_unknown(key)

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
        # Stop and join actual owned workers. No daemon-survival promise to a CLI.
        self.service.close()
        self.return_worker.shutdown(wait=True)

    def callback_service(self, adapter, *, user_ref):
        """Same shared gateway; the callback worker owns its SQLite connection."""
        from runtime.conversation.wecom_callback import WeComCallbackService
        if adapter.channel != 'wecom':raise ValueError('WeCom adapter required')
        self.register_channel('wecom',lambda recipient,text:adapter.send_reply(
            ConversationResponse(recipient,text,'completed',None,None)))
        def factory():
            db=connect(self.service.path)
            try:
                gateway=self.gateway(db,(adapter,),user_ref=user_ref)
            except BaseException:
                db.close();raise
            gateway.owns_connection=True
            return gateway
        return WeComCallbackService(adapter,self.deliveries,factory,on_close=self.close)

    def __enter__(self):return self
    def __exit__(self,*args):self.close()
