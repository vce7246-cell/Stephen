"""Authenticated, project-bound business turns from the daily TUI."""

import asyncio
import json
import re
import sqlite3
import subprocess
from collections import defaultdict
from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from runtime.cli.agent_session import RealAgentSession
from runtime.cli.mock_runtime import LocalMockExecutor, create_plan_only_runtime
from runtime.cli.model_switch import create_standalone_deepseek_client, requested_model, turn_metering
from runtime.cli.proxy_runtime import create_standalone_proxy_client, verify_recorded_proxy_route
from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.gateway import ConversationGateway, conversation_turn_id, decision_session
from runtime.conversation.plan_preview import PlanPreview
from runtime.conversation.store import ConversationStore
from runtime.database.connection import connect
from runtime.harness.service import TaskResult
from runtime.router.orchestration import CodexOrchestrationService
from runtime.router.task_execution import CodexProcessExecutor
from runtime.scope.files import ProjectFileService, _no_redirect
from runtime.scope.store import ScopeStore


_AFTER_PLAN_APPROVAL = '若要继续，请输入“创建任务并预览执行”。'


class TaskResultInbox:
    def __init__(self):
        self.executions = {}  # Execution -> originating project; None once displayed.
        self.listener = None

    def wake(self):
        if self.listener is not None:
            self.listener.set()


def is_project_control(text):
    from runtime.cli.daily_task import is_task_control
    text = text.strip()
    return (is_task_control(text) or text.startswith(('计划预览：', '计划预览:', '批准计划', '拒绝计划',
                                                       '修订计划', '取消计划', '确认操作', '/task '))
            or text in {'查看当前计划', '签收', '签收当前任务'})


class DailyProjectRuntime:
    def __init__(self, db, database, user, sender, settings, lifetime):
        self.db, self.database, self.user, self.sender = db, database, user, sender
        self.settings, self.lifetime = settings, lifetime
        self.scope = ScopeStore(db)
        self.tasks = None
        self.routes = {}
        self.result_inboxes = defaultdict(TaskResultInbox)

    def require_location(self, project, *, scope=None):
        root, _ = ProjectFileService(scope or self.scope)._root(self.user, project.project_id)
        cwd = Path.cwd()
        _no_redirect(cwd)
        if not cwd.is_relative_to(root):
            raise ValueError('请在当前项目已授权的目录内启动 Stephen。')

    def notification_project(self):
        # Notification reads may overlap the foreground turn's SQLite transaction.
        try:
            with closing(connect(self.database)) as db:
                scope = ScopeStore(db)
                project = scope.current(self.user)
                if project and project.status == 'active' and project.sensitivity == 'standard':
                    self.require_location(project, scope=scope)
                    return project.project_id
        except (OSError, ValueError, sqlite3.Error):
            pass
        return None

    def task_service(self):
        if self.tasks is None:
            self.tasks = self.lifetime.enter_context(
                CodexOrchestrationService(self.database, CodexProcessExecutor(
                    model=self.settings.get('execution_model')), plan_bound=True))
        return self.tasks

    def route_settings(self):
        if not self.settings:
            raise ValueError('日常项目流程尚未配置。请检查用户 ~/.stephen/config.toml 的 [task] 配置。')
        metadata, secrets = Path(self.settings['proxy_config']), Path(self.settings['proxy_secret_store'])
        _no_redirect(metadata)
        _no_redirect(secrets)
        if not secrets.is_dir():
            raise ValueError('CLIProxyAPI Broker 目录不可用。')
        settings = json.loads(metadata.read_text(encoding='utf-8'))
        if not isinstance(settings, dict) or not isinstance(settings.get('expires_at'), str):
            raise ValueError('CLIProxyAPI 模型绑定缺少有效的到期时间。')
        deadline = datetime.fromisoformat(settings['expires_at'])
        if deadline.utcoffset() is None:
            raise ValueError('CLIProxyAPI 模型绑定的到期时间缺少时区。')
        return settings, secrets, deadline

    def approved_local_plan(self, session, project):
        saved = PlanPreview.stored(self.db, session, self.user, project.project_id)
        if not saved or saved['status'] != 'approved':
            return None
        plan = saved['plan']
        settings, secrets, deadline = self.route_settings()
        batch_id = self.settings['proxy_batch_id']
        registration = self.db.execute("""SELECT b.exact_model_identity,b.starts_at,b.expires_at FROM conversation_canary_batches b
            LEFT JOIN automation_grants g ON g.grant_id=b.authorization_ref
            WHERE b.batch_id=? AND b.user_id=? AND b.project_id=? AND b.status IN ('active','expired')
              AND (b.metering_kind<>'subscription_calls' OR (g.workflow_id='conversation-subscription-canary'
                   AND g.user_ref=b.user_id AND g.status='active' AND g.revoked_at IS NULL))""",
            (batch_id, self.user, project.project_id)).fetchone()
        if not registration or not self.scope.model_access_active(self.user, project.project_id, registration[0]):
            raise ValueError('当前项目或模型授权不可用，请核对项目、模型授权和预算批次。')
        if deadline > datetime.now(timezone.utc):
            # Preserve current (including legacy) approvals, rechecking the live
            # registration on warm sessions too. Constructing a client sends nothing.
            client = create_standalone_proxy_client(settings, self.user, self.db, self.database, secrets)
            if PlanPreview(self.db, client, batch_id).model_id != registration[0]:
                raise ValueError('当前项目或模型授权不可用，请核对项目、模型授权和预算批次。')
            return plan
        # Tie the approved version to its original draft and ledger entry. Only local
        # controls use this receipt. A new model request always needs a live Broker.
        draft = self.db.execute("""SELECT m.sender_ref,m.message_id,m.response_json FROM conversation_messages m
            JOIN conversation_sessions s USING(channel,conversation_ref,sender_ref)
            WHERE s.harness_session_ref=? AND s.user_ref=? AND m.channel='cli' AND m.status='completed'
              AND json_extract(m.response_json,'$.execution_context.kind')='local_mock_plan'
              AND json_extract(m.response_json,'$.execution_context.status')='pending'
              AND json_extract(m.response_json,'$.execution_context.plan.plan_id')=?
              AND json_extract(m.response_json,'$.execution_context.plan.version')=?
            ORDER BY m.rowid DESC LIMIT 1""", (session, self.user, plan['plan_id'], plan['version'])).fetchone()
        if not draft or json.loads(draft['response_json'])['execution_context']['plan'] != plan:
            raise ValueError('当前项目或模型授权不可用，请核对计划及其原始派发记录。')
        receipt = self.db.execute("""SELECT c.dispatched_at FROM conversation_model_calls c
            WHERE c.turn_id=? AND c.session_id=? AND c.user_id=? AND c.project_id=? AND c.canary_batch_id=?
              AND c.exact_model_identity=? AND c.call_stage='answer' AND c.status='known' AND c.outcome='completed'
              AND ?<=c.dispatched_at AND c.dispatched_at<?
              AND 2=(SELECT COUNT(*) FROM conversation_model_budgets p JOIN automation_grants g
                     ON g.grant_id=p.authorization_ref AND g.user_ref=c.user_id
                     WHERE p.budget_id IN (c.user_budget_id,c.project_budget_id) AND p.user_id=c.user_id
                       AND p.exact_model_identity=c.exact_model_identity AND p.status='active'
                       AND g.status='active' AND g.revoked_at IS NULL)""",
            (conversation_turn_id('cli', draft['sender_ref'], draft['message_id']),
             decision_session(session, self.user, project.project_id), self.user, project.project_id,
             batch_id, registration[0], registration['starts_at'], registration['expires_at'])).fetchone()
        if not receipt:
            raise ValueError('当前项目或模型授权不可用，请核对项目、模型授权和预算批次。')
        identity = verify_recorded_proxy_route(self.db, settings,
                                               self.user, datetime.fromisoformat(receipt['dispatched_at']))
        if identity != registration[0]:
            raise ValueError('当前项目或模型授权不可用，请核对已登记的模型绑定。')
        return plan

    def require_route(self, project, channel='CLIProxyAPI'):
        if channel not in self.routes:
            settings, secrets, _ = self.route_settings()
            if channel == 'DeepSeek':
                if not self.settings.get('deepseek_config'):
                    raise ValueError('DeepSeek 未配置，未派发请求。')
                config, store, tokenizer = (Path(self.settings[key]) for key in
                    ('deepseek_config', 'deepseek_secret_store', 'deepseek_tokenizer_file'))
                for path in (config, store, tokenizer):
                    _no_redirect(path)
                try:
                    client = create_standalone_deepseek_client(
                        json.loads(config.read_text(encoding='utf-8')), self.user, self.db, self.database,
                        store, None, settings['assistant_root'], tokenizer_path=tokenizer)
                except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error):
                    raise ValueError('DeepSeek 绑定、计价或分词器不可用，未派发请求。') from None
                batch = self.settings['deepseek_batch_id']
            else:
                client = create_standalone_proxy_client(settings, self.user, self.db, self.database, secrets)
                batch = self.settings['proxy_batch_id']
            route = self.lifetime.enter_context(
                create_plan_only_runtime(self.database, self.user, LocalMockExecutor(), client, batch))
            self.routes[channel] = PlanPreview(self.db, client, batch), route, client
        admission, route, client = self.routes[channel]
        if project.status != 'active' or project.sensitivity != 'standard' or not admission.admitted_project(self.user, project):
            raise ValueError('当前项目或模型授权不可用，请核对项目、模型授权和预算批次。')
        provider_config = getattr(client.provider, 'conversation_config', None)
        if provider_config:
            from runtime.credentials import deepseek, local_proxy
            from runtime.credentials.repository import CredentialMetadataRepository
            transport = provider_config.transport
            workflow = deepseek.MODEL_GRANT if channel == 'DeepSeek' else local_proxy.MODEL_GRANT
            try:
                local_proxy._check(CredentialMetadataRepository(self.db), transport.use, transport.binding_revision,
                                   local_proxy.utc_now(), workflow)
            except ValueError:
                raise ValueError('当前模型的 Broker 授权已失效，未派发请求。') from None
        return admission, route


class ProjectConversation:
    def __init__(self, runtime, session_id):
        self.runtime, self.session_id = runtime, session_id
        self.adapter = LocalMockAdapter({runtime.sender: runtime.user}, channel='cli')
        self.conversation = ConversationGateway(self, ConversationStore(runtime.db), (self.adapter,))
        self.planners = {}
        self.selected_channel = None
        self.selected_project = None
        self.shown_plan = None

    def discard_display(self):
        self.shown_plan = None
        service = getattr(self.runtime, 'tasks', None)
        reviewed = getattr(service, 'daily_review_shown', None)
        if reviewed and reviewed[:2] == (self.runtime.user, self.session_id):
            service.daily_review_shown = None

    def create_session(self, user):
        row = self.runtime.db.execute('SELECT user_ref FROM tui_sessions JOIN harness_sessions USING (session_id) '
                                      'WHERE session_id=?', (self.session_id,)).fetchone()
        if not row or row[0] != user or user != self.runtime.user:
            raise ValueError('日常会话身份不匹配。')
        return self.session_id

    def interactive(self, session, user, text):
        from runtime.cli.daily_task import DailyTaskFlow, is_task_control, requires_new_task_authority
        runtime = self.runtime
        if session != self.session_id or user != runtime.user:
            raise ValueError('日常会话身份不匹配。')
        text = text.strip()
        project = runtime.scope.current(user)
        if project is None:
            return TaskResult(uuid4().hex, 'blocked', '当前项目已变化。')
        target = requested_model(text)
        if target:
            # An unavailable explicit selection must block the next question as well.
            self.selected_channel, self.selected_project = target, project.project_id
        try:
            runtime.require_location(project)
            if target:
                admission, _ = runtime.require_route(project, target)
                label = target + ' / ' + admission.model_id.rsplit('|', 1)[0]
                return TaskResult(uuid4().hex, 'completed', '当前渠道：' + label,
                                  execution_context=dict(kind='daily_model_selection', model=label))
            approved = None
            if text in {'查看当前计划', '查看当前会话', '批准计划'} or requires_new_task_authority(text):
                approved = runtime.approved_local_plan(session, project)
            if is_task_control(text):
                if requires_new_task_authority(text) and approved is None:
                    runtime.require_route(project)
                flow = DailyTaskFlow(runtime.db, user, session, runtime.task_service())
                reply = flow.handle(text)
                submission = (dict(kind='daily_task_submitted', execution_id=flow.submitted_execution,
                                   project_id=project.project_id) if flow.submitted_execution else None)
                return TaskResult(uuid4().hex, 'completed', reply, execution_context=submission)
            if approved is not None:
                reference = f"{approved['plan_id']} v{approved['version']}"
                reply = f"计划 {reference}｜已批准。"
                if text != '批准计划':
                    reply += '\n' + '\n'.join(f'{key}：{value}' for key, value in approved['sections'].items())
                return TaskResult(uuid4().hex, 'completed', reply + '\n' + _AFTER_PLAN_APPROVAL)
            control = is_project_control(text) or text == '查看当前会话'
            if self.selected_channel and self.selected_project != project.project_id and not control:
                raise ValueError('当前项目已变化，请为本项目重新选择问答渠道。')
            if self.selected_channel == 'DeepSeek' and text.startswith(('计划预览：','计划预览:', '修订计划')):
                raise ValueError('开发计划使用已登记的规划模型。请先切回 CLIProxyAPI。')
            channel = 'CLIProxyAPI' if control else self.selected_channel or 'CLIProxyAPI'
            admission, route = runtime.require_route(project, channel)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            notice = dict(kind='daily_model_selection', model=target + ' / 不可用') if target else None
            return TaskResult(uuid4().hex, 'blocked', str(exc), execution_context=notice)
        short = re.fullmatch(r'(批准|拒绝|取消)计划|修订计划[：:]\s*(.+)', text.strip(), re.DOTALL)
        if short:
            shown = self.shown_plan
            if not shown or shown[0] != project.project_id:
                return TaskResult(uuid4().hex, 'waiting_input', '请先查看当前计划，核对版本后再决定。')
            text = ((short[1] + '计划 ' + shown[1]) if short[1] else
                    ('修订计划 ' + shown[1] + '：' + short[2]))
        from runtime.conversation.control_commands import command_kind
        if text.startswith(('确认操作', '/task ')) or text in {'确认', '取消', '执行', '同意', '不执行'} or command_kind(text) == 'write':
            return TaskResult(uuid4().hex, 'waiting_input', '请明确要操作的计划或任务。执行只接受本次预览的独立确认码。')
        if channel not in self.planners:
            self.planners[channel] = route.gateway(runtime.db, (self.adapter,), user_ref=user).agent.decision_agent
        planner = self.planners[channel]
        result = admission.control(session, user, text, planner.interactive)
        if result is None:
            project_data = 'available'
            if self.selected_channel and not control:
                project_data = 'none' if channel == 'DeepSeek' else 'on_plan'
            result = planner.interactive(session, user, text, project_data=project_data)
        data = result.execution_context or {}
        if data.get('kind') in {'local_mock_plan', 'local_mock_plan_view'}:
            if data.get('status') == 'pending':
                plan = data['plan']
                sections = '\n'.join(f'{key}：{value}' for key, value in plan['sections'].items())
                return replace(result, text=f"开发计划 v{plan['version']}｜待审批\n{sections}\n"
                               "请回复“批准计划”“拒绝计划”“取消计划”或“修订计划：补充要求”。"
                               "批准计划只记录此版本，执行另行确认。")
            if data.get('status') == 'approved':
                return replace(result, text=result.text + '\n' + _AFTER_PLAN_APPROVAL)
        return result

    def receive(self, text):
        runtime = self.runtime
        payload = dict(message_id=uuid4().hex, sender_ref=runtime.sender, conversation_ref=self.session_id,
                       text=text, received_at=datetime.now(timezone.utc).isoformat())
        response = self.conversation.receive('cli', payload)
        usage, event = turn_metering(runtime.db, runtime.user, runtime.sender, payload['message_id'])
        if usage:
            response = replace(response, text=response.text + '\n' + usage,
                               execution_context={**(response.execution_context or {}), 'daily_usage': event})
        data = response.execution_context or {}
        if data.get('kind') in {'local_mock_plan', 'local_mock_plan_view'}:
            plan = data['plan']
            self.shown_plan = ((plan['project_id'], f"{plan['plan_id']} v{plan['version']}")
                               if data['status'] == 'pending' else None)
        return response


class DailyAgentSession(RealAgentSession):
    def __init__(self, gateway, session_id, user_ref, *, reply_models, project):
        super().__init__(gateway, session_id, user_ref, reply_models=reply_models)
        self.project = ProjectConversation(project, session_id)

    @property
    def model_label(self):
        runtime = self.project.runtime
        project = runtime.scope.current(self.user_ref)
        if project is None:
            return None
        # Project turns dispatch through their bound batch, independently of the personal reply picker.
        channel = self.project.selected_channel
        if channel and self.project.selected_project != project.project_id:
            return '—'
        key = 'deepseek_batch_id' if channel == 'DeepSeek' else 'proxy_batch_id'
        row = runtime.db.execute(
            "SELECT exact_model_identity FROM conversation_canary_batches WHERE batch_id=? AND user_id=? AND project_id=?",
            (runtime.settings.get(key), self.user_ref, project.project_id)).fetchone()
        if row and runtime.scope.model_access_active(self.user_ref, project.project_id, row[0]):
            model = row[0].rsplit('|', 1)[0]
            return f'{channel} / {model}' if channel else model
        return '—'

    def _queue_submission(self, response):
        context = getattr(response, 'execution_context', None) or {}
        if context.get('kind') == 'daily_task_submitted':
            inbox = self.project.runtime.result_inboxes[self.session_id]
            inbox.executions.setdefault(context['execution_id'], context['project_id'])
            inbox.wake()

    async def _terminal_notice(self, execution):
        from runtime.cli.task_review import completion_summary
        runtime = self.project.runtime
        service = runtime.tasks

        def summary():
            with closing(connect(runtime.database)) as db:
                return completion_summary(db, self.user_ref, self.session_id, service, execution)

        try:
            # Register against the original future; already-finished jobs wake immediately.
            finished = Future()
            subscribed = await asyncio.to_thread(service.on_completion, self.user_ref, self.session_id,
                                                  execution, lambda: finished.set_result(None))
            if subscribed:
                await asyncio.shield(asyncio.wrap_future(finished))
            return await asyncio.to_thread(summary)
        except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError):
            return '执行结果待核验。输入“查看执行结果”可检查交付记录。'

    async def task_notifications(self):
        runtime = self.project.runtime
        inbox = runtime.result_inboxes[self.session_id]
        listener = inbox.listener = asyncio.Event()
        try:
            while True:
                listener.clear()
                for execution, project_id in tuple(inbox.executions.items()):
                    if not project_id or await asyncio.to_thread(runtime.notification_project) != project_id:
                        continue
                    text = await self._terminal_notice(execution)
                    if (await asyncio.to_thread(runtime.notification_project) == project_id
                            and inbox.listener is listener and inbox.executions[execution] == project_id):
                        inbox.executions[execution] = None
                        yield text
                await listener.wait()
        finally:
            if inbox.listener is listener:
                inbox.listener = None

    async def send(self, msg):
        inbox = self.project.runtime.result_inboxes.get(self.session_id)
        if inbox:
            inbox.wake()
        personal = self.project.runtime.scope.current(self.user_ref) is None
        if personal:
            self.project.discard_display()
            target = requested_model(msg)
            if target:
                self.project.selected_channel, self.project.selected_project = target, None
            if target or self.project.selected_channel:
                yield {'type': 'error', 'message': '请在已授权的项目及对应目录中选择问答渠道。'}
                return
        if personal and not self.interrupted and is_project_control(msg):
            yield {'type': 'error', 'message': '请先选择获准的项目，并在已授权的项目目录中打开日常 Stephen 会话。'}
            return
        if self.interrupted or personal:
            async for event in super().send(msg):
                yield event
            return
        # A claimed turn may commit locally after the operator interrupts its display.
        # Join it before closing the owning session and its database.
        worker = asyncio.create_task(asyncio.to_thread(self.project.receive, msg))
        try:
            response = await asyncio.shield(worker)
        except asyncio.CancelledError:
            result, = await asyncio.gather(worker, return_exceptions=True)
            if not isinstance(result, BaseException):
                self._queue_submission(result)
            self.project.discard_display()
            raise
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            self.project.discard_display()
            yield {'type': 'error', 'message': str(exc)}
            return
        try:
            context = getattr(response, 'execution_context', None) or {}
            if context.get('kind') == 'daily_model_selection':
                yield {'type': 'model_changed', 'model': context['model']}
            if context.get('daily_usage'):
                yield context['daily_usage']
            if self.interrupted:
                self.project.discard_display()
                self.interrupted = False
                yield {'type': 'error', 'message': '生成已中断'}
            elif response.status in {'error', 'blocked'}:
                self.project.discard_display()
                yield {'type': 'error', 'message': response.text}
            else:
                yield {'type': 'text_delta', 'text': response.text}
                yield {'type': 'done'}
        finally:
            self._queue_submission(response)
