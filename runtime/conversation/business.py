"""Shared assembly and presentation for authenticated CLI and WeCom messages."""
import json
import re
from dataclasses import replace

from runtime.conversation.contracts import ConversationResponse
from runtime.conversation.gateway import ConversationGateway
from runtime.conversation.model_binding import ConversationModelBinding
from runtime.conversation.store import ConversationStore
from runtime.conversation.control import ControlAgent
from runtime.conversation.control_approval import ControlApproval
from runtime.conversation.dialogue import DialogueAgent
from runtime.goals.gateway import GoalGateway
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.memory.service import MemoryManagementGateway
from runtime.memory.store import MemoryStore
from runtime.scope.gateway import ScopeGateway
from runtime.scope.store import ScopeStore


def readable(text):
    """Render known inspection views; authorization and execution previews stay intact."""
    offset = text.find('{')
    if offset >= 0:
        try:
            data = json.loads(text[offset:])
        except ValueError:
            data = None
        if isinstance(data,dict) and isinstance(data.get('scope'),dict) and 'goals' in data:
            lines = ['当前项目：' + data['scope']['project_name']]
            labels = {'UNKNOWN':'待补充或核实','available':'可用','conflict':'有冲突',
                      'stale':'来源已变化','indeterminate':'暂时无法核实','expired':'已过期'}
            for name, field in data.get('project_profile',{}).items():
                entries = field.get('entries',[])
                lines.append(name+'：'+('；'.join(e['value'] for e in entries) or '待补充')+
                             '（'+labels.get(field['status'],'待核实')+'）')
            states = {'confirmed':'已确认','planned':'待办','in_progress':'进行中',
                      'completed':'已验收','blocked':'受阻','paused':'已暂停',
                      'terminated':'已终止','needs_verification':'待核验','cancelled':'已取消','draft':'草稿'}
            for goal in data['goals']:
                lines.append('目标：'+goal['title']+'（'+states.get(goal['status'],'待核实')+'）')
                for task in goal['tasks']:
                    lines.append('  '+task['title']+'：'+states.get(task['status'],'待核实'))
            if data.get('truncated'):
                lines.append('部分资料未包含在此摘要中，请缩小范围查看。')
            lines.append('需要来源和版本时，可说“查看技术细节：当前项目上下文”。')
            return '\n'.join(lines)
    # Only remove generated reference annotations, never identifiers in user/model content.
    text = re.sub(r'\n依据 ID：[0-9a-f、]+', '\n依据可在项目上下文中查看。', text)
    text = re.sub(r'（ID：[0-9a-f-]{8,36}，状态：', '（状态：', text)
    text = re.sub(r'（[0-9a-f-]{8,36}）', '', text)
    text = re.sub(r'\|[0-9a-f]{16}(?=[｜）\s])', '', text)
    if text.startswith('当前模式：项目｜'):
        text = re.sub(r'（[0-9a-f]{8}；(普通|敏感)）', r'（\1）', text)
    if text.startswith('项目：\n'):
        text = re.sub(r'(?m)^[0-9a-f]{8}｜', '', text)
    return text


class BusinessGateway:
    def __init__(self, gateway, user_ref, humanize):
        self.gateway, self.user_ref, self.humanize = gateway,user_ref,humanize
        # Retain existing protocol inspection surfaces.
        self.agent, self.store, self.adapters = gateway.agent,gateway.store,gateway.adapters

    def after_reply(self, channel, payload, response):
        runtime = getattr(self, 'orchestration_runtime', None)
        if runtime:
            runtime.after_reply(self, channel, payload, response)

    def close(self):
        if getattr(self,'owns_connection',False):self.store.db.close()

    def receive(self, channel, payload):
        adapter = self.adapters[channel]
        message = adapter.normalize(payload)
        user = adapter.authenticate(message)
        if self.user_ref is not None and user != self.user_ref:
            return ConversationResponse(message.conversation_ref,'当前身份与此入口不匹配。','blocked',None,None)
        text = message.text.strip()
        technical = text.startswith('查看技术细节：')
        result = self.gateway.receive(channel,payload)
        if not self.humanize or technical:
            return result
        visible = result.text
        pending = self.store.db.execute(
            'SELECT a.* FROM natural_control_approvals a '
            'JOIN conversation_sessions s ON s.harness_session_ref=a.session_id '
            "WHERE s.channel=? AND s.sender_ref=? AND s.conversation_ref=? AND s.user_ref=? AND a.user_ref=? "
            "AND a.status='pending'", (channel,message.sender_ref,message.conversation_ref,user,user)).fetchone()
        code = re.search(r'确认操作 ([0-9a-f]{8})', visible)
        if code and result.status == 'waiting_input':
            valid = (pending and pending['approval_code'] == code[1]
                     and ControlApproval(self.store.db).pending(pending['session_id'], user,
                                                               pending['command'], pending['project_id']))
            if not valid:
                return replace(result,text='这项待确认操作已失效或已处理，请重新说明要做什么。')
            visible = visible.replace('确认操作 ' + code[1], '确认')
            visible = re.sub(r'CLI[^。\n]*。?', '', visible)
            if pending['command'].startswith(('进入项目', '进入个人模式', '创建项目', '归档项目')):
                visible = visible.replace('｜操作：' + pending['command'], '')
                visible = re.sub(r'进入项目\s*[0-9a-f-]{8,36}', '进入该项目', visible)
                visible = visible.replace('原确认码和有效期保持不变', '原操作和有效期保持不变')
                visible = visible.replace('切换后请重发原任务。', '只切换当前模式，不执行任务，也不增加授权。')
            visible = visible.replace('“确认”或“确认”', '“确认”')
        return replace(result,text=readable(visible))


def business_gateway(db, adapters, *, user_ref=None, planner_model=None, planner_fallback=None,
                     response_model=None, natural_only=False, confirmed_command=None,
                     agent=None, research=None, enabled=None, humanize=True, project_enabled=True,
                     codex_executor=None, codex_plans=None, codex_orchestration=None, decision_agent=None,
                     calendar_query=None, build_decision_agent=None):
    # Both channel adapters and explicit DI must retain the same admission rule.
    models = ConversationModelBinding()
    planner_model, planner_fallback, response_model = map(
        models.bind, (planner_model, planner_fallback, response_model))
    if agent is not None:
        agent = models.bind_agent(agent)
    if build_decision_agent is not None:
        if agent is None or decision_agent is not None:
            raise ValueError("decision agent factory requires one main agent")
        decision_agent = build_decision_agent(agent)
    codex_execution = None
    if codex_executor is not None:
        if not getattr(codex_executor, 'is_mock', False):
            raise ValueError('shared natural execution is Mock-only in MVP-3B.2')
        from runtime.router.task_execution import CodexTaskExecution
        codex_execution = CodexTaskExecution(db, codex_executor)
    dialogue = DialogueAgent(db,user_ref,response_model) if user_ref and response_model is not None else None
    if agent is None:
        agent = dialogue or ControlAgent(db)
    elif dialogue is not None:
        from runtime.harness import Harness
        delegate = agent
        class OrdinaryGateway:
            harness = delegate.harness

            def create_session(self, user):
                return delegate.create_session(user)

            def interactive(self, session, user, text):
                if (ScopeStore(db).current(user) is None
                        and Harness.ordinary_response_allowed(text)
                        and not text.startswith('用独立模型回答：')
                        and dialogue.allowed(user,response_model)):
                    return dialogue.interactive(session,user,text)
                return delegate.interactive(session,user,text)
        agent = OrdinaryGateway()
    agent = MemoryManagementGateway(agent,MemoryStore(db))
    if enabled is not None:
        from runtime.conversation.help import CapabilityHelpGateway
        agent = CapabilityHelpGateway(agent,enabled)
    goals = GoalStore(db)
    scoped = ScopeGateway(GoalGateway(agent,goals,GoalTaskStore(db),research=research),ScopeStore(db),
                          project_model=response_model if project_enabled else None, planner_model=planner_model,
                          planner_fallback=planner_fallback,response_model=response_model,
                          natural_only=natural_only,confirmed_command=confirmed_command,dialogue=dialogue,
                          codex_execution=codex_execution,codex_plans=codex_plans,
                          codex_orchestration=codex_orchestration,decision_agent=decision_agent,
                          calendar_query=calendar_query)
    return BusinessGateway(ConversationGateway(scoped,ConversationStore(db),adapters),user_ref,humanize)
