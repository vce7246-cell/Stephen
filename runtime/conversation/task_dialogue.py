"""Local, bounded Task clarification; only ControlApproval can authorize creation."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import re
from uuid import uuid4

from runtime.cli.state import control_revision
from runtime.conversation.control_approval import ControlApproval
from runtime.conversation.intent_routing import discussion_request
from runtime.conversation.scope_intent import project_labels
from runtime.database.repositories import transaction
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.harness.service import TaskResult
from runtime.memory.service import _SENSITIVE


def _now():
    return datetime.now(timezone.utc)


class TaskDialogue:
    def __init__(self, store):
        self.store, self.db = store, store.db

    def _latest(self, session, user):
        rows = self.db.execute(
            'SELECT m.response_json FROM conversation_messages m JOIN conversation_sessions s '
            'ON s.channel=m.channel AND s.sender_ref=m.sender_ref AND s.conversation_ref=m.conversation_ref '
            "WHERE s.harness_session_ref=? AND s.user_ref=? AND m.status='completed' "
            'ORDER BY m.rowid DESC LIMIT 10', (session, user)).fetchall()
        for row in rows:
            data = json.loads(row[0]).get('task_draft')
            if data is not None:
                return data
        return None

    @staticmethod
    def _result(text, data=None, *, waiting=True):
        return TaskResult(str(uuid4()), 'waiting_input' if waiting else 'completed', text,
                          task_draft=data)

    def cancel(self, session, user):
        data = self._latest(session, user)
        if data and data['status'] in {'clarifying', 'ready'}:
            return self._result('已取消本次任务草稿，没有创建任务，也没有启动执行。',
                                {**data, 'status': 'cancelled'}, waiting=False)
        return None

    def applied(self, session, user, command, result):
        data = self._latest(session, user)
        if data and data['status'] == 'ready' and data.get('command') == command:
            if result.state == 'completed':
                return replace(result, text=f'已创建待办任务：{data["title"]}。'
                    '本次只创建任务，没有启动 Codex 或其他执行，也没有增加授权。',
                    task_draft={**data, 'status': 'created'})
            return replace(result, task_draft={**data, 'status': 'invalid'})
        return result

    @staticmethod
    def explicit_request(text):
        """An explicit Task control, rather than a new request for the main planner."""
        return TaskDialogue._request(text) and bool(re.match(
            r'^(?:(?:请|帮我|替我|我想要|我想|我需要|现在|接下来)\s*)*'
            r'(?:创建(?:一个)?任务|新建(?:一个)?任务|新增(?:一个)?任务|添加(?:一个)?任务)',text))

    @staticmethod
    def _request(text):
        if discussion_request(text) or re.search(r'不要|先别|暂不|能否|是否|应该|[？?]', text):
            return False
        return bool(re.match(r'^(?:(?:请|帮我|替我|我想要|我想|我需要|现在|接下来)\s*)*'
            r'(?:让\s*(?:Codex|Claude\s*Code)\s*)?(?:在\s*.+?\s*(?:项目)?\s*)?(?:创建(?:一个)?任务|新建(?:一个)?任务|新增(?:一个)?任务|'
            r'添加(?:一个)?任务|修复|修改|实现|编写|开发|完善|优化|新增|添加)', text)
            and re.search(r'任务|README|文件|代码|页面|接口|测试|功能|链接|脚本|登录|按钮|项目', text, re.I))

    @staticmethod
    def _fields(text):
        # Natural clauses are data, not an instruction to modify those files now.
        text = re.sub(r'[，,]\s*(只(?:修改|改|涉及|新增|添加|处理)[^，,；;。\n]+)', r'；范围：\1', text)
        text = re.sub(r'[，,]\s*(?:完成后|验收时|验收要求是|完成标准是)', '；验收：', text)
        fields = {}
        labels = {'目标': 'goal_name', '范围': 'scope', '验收标准': 'criteria',
                  '完成标准': 'criteria', '验收': 'criteria', '需求': 'title', '任务': 'title'}
        pattern = r'(?:^|[；;。\n])\s*(目标|范围|验收标准|完成标准|验收|需求|任务)(?:改为|改成)?[：:]\s*'
        matches = list(re.finditer(pattern, text))
        for index, match in enumerate(matches):
            end = matches[index+1].start() if index+1 < len(matches) else len(text)
            key = labels[match[1]]
            if key in fields:
                raise ValueError('同一项信息出现多次，请明确保留哪一项。')
            fields[key] = text[match.end():end].strip('；;。 \n')
        if not fields.get('title') and TaskDialogue._request(text):
            head = text[:matches[0].start()] if matches else text
            head = re.sub(r'^在\s*.+?\s*项目\s*', '', head)
            head = re.sub(r'^(?:(?:请|帮我|替我|我想要|我想|我需要|现在|接下来)\s*)+', '', head)
            head = re.sub(r'^让\s*(?:Codex|Claude\s*Code)\s*', '', head)
            head = re.sub(r'^(?:创建|新建|新增|添加)(?:一个)?任务[：:]?\s*', '', head)
            fields['title'] = head.strip('；;。 ')
        return fields

    def resolve(self, session, user, text):
        with transaction(self.db):
            result = self._resolve(session, user, text)
            if result is not None and (not result.task_draft or result.task_draft['status'] != 'ready'):
                # A new clarification cannot leave a different old action confirmable.
                ControlApproval(self.db).cancel(session, user)
            return result

    def _resolve(self, session, user, text):
        # Do not reinterpret any existing fixed command (e.g. 添加任务依赖).
        from runtime.conversation.control_commands import command_kind
        if command_kind(text) is not None:
            return None
        project = self.store.current(user)
        project_id = project.project_id if project else None
        old = self._latest(session, user)
        fresh = self._request(text)
        active = old and old['status'] in {'clarifying', 'ready'}
        choosing_goal = active and old['waiting'] == 'goal_name' and any(
                g.title == text for g in GoalStore(self.db, project_id).list(user))
        answering = (active and old['status'] == 'clarifying' and old['waiting']
                     and text != old.get('request') and not re.match(
                         r'^(?:请|帮我|替我|我想|我需要|在|创建|新建|新增.*任务|添加.*任务)', text)
                     and not re.match(r'^(?:目标|范围|验收标准|完成标准|验收|任务|需求)(?:改为|改成)?[：:]', text))
        if choosing_goal:
            fresh = False
        elif answering:
            fresh = False
        edit = re.match(r'^(?:目标|范围|验收标准|完成标准|验收|任务|需求)(?:改为|改成)?[：:]', text)
        if not fresh and (not active or discussion_request(text)):
            return None
        # Fixed commands, queries and mode controls remain owned by their original routers.
        if not fresh and re.match(r'^(?:返回|回到|进入|切到|切换|换个项目|换项目|退出|归档|列出|查看|查询)', text):
            return None
        if not fresh and old['status'] == 'ready' and not edit:
            return None
        if len(text) > 1000 or _SENSITIVE.search(text):
            return self._result('这段需求含敏感信息或过长，请去除秘密信息并缩短后重新说明。',
                                {**old, 'status': 'invalid'} if active else None)
        if re.search(r'随便|你决定|不知道|还没想好|自动执行|立即执行', text) or text in {'好的', '好', '行', '可以', '嗯'}:
            data = dict(old) if active else None
            if data:
                data['status'] = 'clarifying'
            if data and edit:
                fields = self._fields(text)
                for key in fields:
                    data[key] = ''
                    data['waiting'] = key
                data['status'] = 'clarifying'
                if 'goal_name' in fields:
                    data['goal_id'] = None
            return self._result('请明确任务的范围和验收标准；本轮只创建待办任务，不会替你决定或启动执行。', data)
        revision = control_revision(self.db, user)
        if not fresh and (old['project_id'] != project_id or old['state_revision'] != revision
                          or _now() >= datetime.fromisoformat(old['expires_at'])):
            return self._result('模式、目标或状态已变化，或草稿已过期。请在当前模式重新说明任务需求；本次未创建。',
                                {**old, 'status': 'invalid'})
        if fresh:
            named = [p for p in self.store.projects(user) if p.status == 'active'
                     and any(label and label in text for label in project_labels(p))]
            if len(named) > 1:
                return self._result('需求提到了多个项目。请先明确要在哪个项目创建任务；本次没有切换或创建。')
            if named and named[0].project_id != project_id:
                return self._result(f'这项需求属于项目 {named[0].name}。请先切换到该项目并确认，'
                                    '再提出需求；本次没有切换或创建任务。')
        try:
            changes = ({'goal_name': text} if choosing_goal else
                       {old['waiting']: text} if answering else self._fields(text))
        except ValueError as exc:
            return self._result(str(exc)+'本次没有创建任务。')
        if fresh:
            data = dict(status='clarifying', project_id=project_id, goal_id=None,
                        goal_name='', title='', scope='', criteria='', state_revision=revision,
                        expires_at=(_now()+timedelta(minutes=10)).isoformat(), waiting='', request=text)
        else:
            data = dict(old)
            if not changes:
                changes[data['waiting']] = text
            if changes.get('goal_name') and changes['goal_name'] != data['goal_name']:
                data['goal_id'] = None
        data.update(changes)
        if any(len(data.get(key, '')) > limit or '\n' in data.get(key, '')
               for key, limit in [('title', 120), ('scope', 160), ('criteria', 160), ('goal_name', 80)]):
            return self._result('请缩短任务名称、范围及验收标准，并一次说明一项任务；本次未创建。')
        goals = GoalStore(self.db, project_id)
        available = [g for g in goals.list(user) if g.status == 'confirmed' and not goals.is_completed(g.goal_id)]
        matches = [g for g in available if g.title == data['goal_name']] if data['goal_name'] else available
        if not data['goal_name'] and len(matches) > 1:
            focus = self.db.execute('SELECT * FROM goal_dialogue_focus WHERE session_id=? '
                'AND user_ref=? AND project_id IS ?', (session, user, project_id)).fetchone()
            if (focus and focus['state_revision'] == revision
                    and _now() < datetime.fromisoformat(focus['expires_at'])):
                matches = [g for g in matches if g.goal_id == focus['goal_id'] and g.revision == focus['goal_revision']]
        if data['goal_id']:
            matches = [g for g in matches if g.goal_id == data['goal_id']]
        if not available:
            return self._result('当前模式还没有已确认目标。请先建立并确认目标，再添加任务；本次没有创建目标或任务。',
                                {**data, 'status': 'invalid'})
        if len(matches) != 1:
            data['waiting'] = 'goal_name'
            prompt = '这项任务属于哪个目标？请告诉我名称：'+'、'.join(g.title for g in available[:10])+'。'
        else:
            goal = matches[0]
            data.update(goal_id=goal.goal_id, goal_name=goal.title)
            key = next((key for key in ('title', 'scope', 'criteria') if not data[key]), None)
            data['waiting'] = key or ''
            prompt = {'title': '这项任务具体要达到什么目标？',
                      'scope': '这项任务涉及哪些文件或功能？请明确修改范围，以及哪些内容不要改。',
                      'criteria': '怎样判断任务完成？请说明可核对的验收标准。'}.get(key)
        if data['waiting']:
            return self._result(prompt+'本次只整理需求，没有创建或执行任务；也可以回复“取消”。', data)
        criteria = f'范围：{data["scope"]}；验收：{data["criteria"]}'
        if len(criteria) > 200:
            return self._result('范围和验收标准合计过长，请缩短后重新说明；本次未创建。')
        tasks = GoalTaskStore(self.db, goals)
        existing = [t for t in tasks.list_for_goal(user, data['goal_id'][:8])
                    if t.title == data['title'] and t.success_criteria == criteria]
        if existing:
            return self._result(f'相同的任务已存在：{data["title"]}。本次不重复创建，也不启动执行。',
                                {**data, 'status': 'created'}, waiting=False)
        canonical = f'创建目标任务 {data["goal_id"][:8]}：{data["title"]}；完成标准：{criteria}'
        with transaction(self.db):
            approvals = ControlApproval(self.db)
            pending = approvals.pending(session, user, canonical, project_id)
            preview = approvals.preview(session, user, canonical, project_id)
        if preview is None:
            return self._result('目标或状态已变化，请重新核对任务需求；本次未创建。')
        row = self.db.execute('SELECT expires_at FROM natural_control_approvals WHERE session_id=? AND user_ref=?',
                              (session, user)).fetchone()
        data.update(status='ready', command=canonical, expires_at=row['expires_at'])
        if pending:
            return self._result('此任务已有待确认预览，原操作和有效期保持不变。'
                f'只创建待办任务：{data["title"]}，不执行；请查看原预览，在本会话回复“确认操作 {preview[0]}”或“取消”。', data)
        return self._result(f'任务预览｜{project.name if project else "个人模式"}｜目标：{data["goal_name"]}\n'
            f'任务：{data["title"]}\n范围：{data["scope"]}\n验收标准：{data["criteria"]}\n'
            '确认后只创建待办任务，不执行、不委派，也不增加模型或文件权限。'
            f'10 分钟内在本会话回复“确认操作 {preview[0]}”，也可回复“取消”。', data)
