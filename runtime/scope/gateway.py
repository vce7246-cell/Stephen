"""Deterministic mode boundary around the existing personal Agent Gateway."""

import json
import re
import sqlite3
from uuid import uuid4

from runtime.harness.service import TaskResult
from runtime.model_errors import LLMClientError, LLMInputError, AssistantInstructionError
from runtime.goals.gateway import GoalGateway
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.goals.progress import GoalProgressStore
from runtime.goals.reviews import GoalReviewStore
from runtime.goals.personal_task_links import GoalPersonalTaskLinks
from runtime.scope import archive_queries, delegation, model_authorization, project_memory
from runtime.scope.context import ProjectContextBuilder
from runtime.scope.responder import ProjectContextIncomplete, ProjectResponder, project_model_identity
from runtime.memory.service import MemoryManagementGateway, memory_scope_conflict, previous_memory_correction
from runtime.scope.store import ScopeStore
from runtime.router import AgentRouter
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess
from runtime.conversation.control_intent import ControlIntent, GoalDialogue, local_goal_title
from runtime.conversation.control_approval import ControlApproval
from runtime.conversation.intent_routing import control_request, discussion_request
from runtime.conversation.scope_intent import confirmation_intent, needs_project_choice, resolve_switch, project_labels as _project_labels
from runtime.database.repositories import transaction
from runtime.ai_research.grants import ResearchSourceAccess

_MODE_QUESTION = re.compile(
    r"^(?:请告诉我|请问)?(?:我)?(?:(?:现在|目前|当前)(?:我)?(?:的)?(?:在|是|处于)?(?:哪个|什么)?|(?:在|是|处于)(?:哪个|什么))"
    r"(?:项目|模式)(?:里|中|下)?(?:是(?:哪个|什么))?(?:呢|吗)?[？?]?$")

_PROJECT_GOAL = re.compile(
    r"^(?:项目进展$|创建目标[：:]|列出目标$|我的目标$|列出目标 页 |我的目标 页 |目标详情\s*|目标证据详情\s*|设置目标 |确认目标 |"
    r"暂停目标 |恢复目标 |终止目标 |确认终止目标 |创建目标任务 |"
    r"列出当前任务(?: 页 |$)|列出目标任务 |目标任务详情\s*|添加任务依赖 |移除任务依赖 |开始目标任务 |记录任务证据 |标记任务证据失效 |提出任务证据争议 |确认任务争议已处理 |"
    r"完成目标任务 |阻塞目标任务 |取消目标任务 |设置任务必要性 |关联里程碑任务 |确认目标直接证据 |创建里程碑 |"
    r"列出里程碑 |确认里程碑 |确认待核验证据 |标记目标证据失效 |提出目标证据争议 |确认目标争议已处理 |申请完成目标 |确认完成目标 |复查目标 )")
_ROUTE_ADVICE = re.compile(r"^任务执行建议 ([0-9a-fA-F]{8})$")
_HANDOFF_PREVIEW = re.compile(r"^预览任务委派 ([0-9a-fA-F]{8}) (Codex|ClaudeCode)$")
_HANDOFF_CONFIRM = re.compile(r"^确认任务委派 ([0-9a-fA-F]{8})$")
_CODEX_EXECUTION_REQUEST = re.compile(
    r"^(?:请帮我|请|帮我)?\s*(?:确认)?\s*(?:(?:执行|启动|运行)\s*(?:这次|当前)?\s*Codex\s*(?:交接|委派)?|让\s*Codex\s*(?:开始|执行)\s*(?:这次|当前)?\s*(?:交接|委派))\s*([0-9a-fA-F]{8})?\s*(?:吧)?$", re.I)
_HANDOFF_RETURN = re.compile(r"^登记委派回传 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_HANDOFF_DETAIL = re.compile(r"^委派详情 ([0-9a-fA-F]{8})$")
_HANDOFF_RECEIPT = re.compile(r"^核验委派回执 ([0-9a-fA-F]{8})$")
_HANDOFF_VERIFY = re.compile(r"^核验委派回传 ([0-9a-fA-F]{8}) 证据 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_HANDOFF_REJECT = re.compile(r"^驳回委派回传 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_HANDOFF_CANCEL = re.compile(r"^取消任务委派 ([0-9a-fA-F]{8})$")
_ARTIFACT_REGISTER = re.compile(r"^登记委派产物 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_ARTIFACT_REVIEW = re.compile(r"^核验委派产物 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_ARTIFACT_RETRACT = re.compile(r"^撤回委派产物 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_HANDOFF_PREFIX = ("任务执行建议", "预览任务委派", "确认任务委派", "登记委派回传", "核验委派回传", "驳回委派回传", "委派详情", "核验委派回执", "取消任务委派", "登记委派产物", "核验委派产物", "撤回委派产物")
_PROJECT_MEMORY = re.compile(r"^记住项目(决策|知识)\s+(.{1,80})[：:]\s*(.+)$")
_SCOPE_WRITE = re.compile(r"^(?:进入个人模式$|进入项目(?:\s|[0-9a-fA-F]{8}$)|创建项目[：:]|归档项目 )")
_CHANGE_MEMORY = re.compile(r"^修正项目记忆\s+([0-9a-f-]{36})[：:]\s*(.+)$", re.I)
_DELETE_MEMORY = re.compile(r"^撤回项目记忆\s+([0-9a-f-]{36})$", re.I)
_PURGE_MEMORY = re.compile(r"^删除项目记忆\s+([0-9a-f-]{36})$", re.I)
_MEMORY_VERSIONS = re.compile(r"^查看项目决策版本\s+([0-9a-f-]{36})$", re.I)


class ScopeGateway:
    def __init__(self, agent, store: ScopeStore, project_model=None,
                 planner_model=None, planner_fallback=None, response_model=None, natural_only=False,
                 confirmed_command=None, dialogue=None, codex_execution=None, codex_plans=None,
                 codex_orchestration=None, decision_agent=None, calendar_query=None):
        self.agent, self.store = agent, store
        self.project_model = project_model
        self.planner_model, self.planner_fallback = planner_model, planner_fallback
        self.response_model = response_model or planner_model
        self.natural_only = natural_only
        self.confirmed_command = confirmed_command
        self.dialogue = dialogue
        from runtime.conversation.codex_interaction import NaturalCodexInteraction
        self.codex = NaturalCodexInteraction(store,codex_execution,codex_plans,codex_orchestration)
        self.decision_agent = decision_agent
        self.calendar_query = calendar_query
        self.codex.pending_guard = decision_agent.has_pending if decision_agent else None
        self.harness = agent.harness

    def create_session(self, user_ref: str) -> str:
        return self.agent.create_session(user_ref)

    @staticmethod
    def _result(text: str, *, waiting: bool = False) -> TaskResult:
        return TaskResult(str(uuid4()), "waiting_input" if waiting else "completed", text)

    def _pending_scope_notice(self, session_id, user_ref, command, project_id):
        pending = ControlApproval(self.store.db).pending(session_id, user_ref, command, project_id)
        if pending is not None:
            target = "原操作：" + command
            if command == "进入个人模式":
                target = "拟切换至个人模式"
            match = re.fullmatch(r"进入项目\s*([0-9a-fA-F-]+)", command)
            project = self._project(user_ref, match[1]) if match else None
            if project is not None:
                target = f"拟切换至项目 {project.name}（{project.project_id[:8]}）"
            return self._result(f"此操作已有待确认预览：{target}；可继续回复“确认操作 {pending['approval_code']}”。"
                                "请查看原消息；原确认码和有效期保持不变，本次未修改或续期。"
                                "也可取消；若原回复未收到，请先取消再重新提出操作。", waiting=True)
        return None

    def _project(self, user_ref: str, reference: str):
        matches = [p for p in self.store.projects(user_ref) if
                   p.project_id.startswith(reference) or p.name == reference]
        return matches[0] if len(matches) == 1 else None

    def _local_mode_proposal(self, session_id, user_ref, command):
        resolved = resolve_switch(self.store, session_id, user_ref, command)
        if resolved is None:
            return None
        action, candidates = resolved
        project = self.store.current(user_ref)
        if action is None:
            # A new, unresolved switch must not leave an older switch confirmable.
            with transaction(self.store.db):
                pending = self.store.db.execute("SELECT command FROM natural_control_approvals "
                    "WHERE session_id=? AND user_ref=? AND status='pending'", (session_id, user_ref)).fetchone()
                if pending and pending[0].startswith(('进入项目', '进入个人模式')):
                    ControlApproval(self.store.db).cancel(session_id, user_ref)
            options = '、'.join(f'{p.name}（{p.project_id[:8]}）' for p in candidates[:10]) or '暂无活跃项目'
            return self._result(f'项目指向尚未确认。你想进入哪个项目？候选：{options}。'
                                '请告诉我项目名称，本次未切换。', waiting=True)
        if action == '进入个人模式' and project is None:
            return self._result('当前模式：个人。')
        if project and action == '进入项目 ' + project.project_id[:8]:
            return self._result(f'当前已在项目 {project.name}（{project.project_id[:8]}）。')
        with transaction(self.store.db):
            project_id = project.project_id if project else None
            repeated = self._pending_scope_notice(session_id, user_ref, action, project_id)
            if repeated is not None:
                return repeated
            preview = ControlApproval(self.store.db).preview(session_id, user_ref, action, project_id)
        if preview is None:
            return self._result('当前模式或项目已变化，请重新告诉我想进入哪个项目。', waiting=True)
        code, target = preview
        return self._result(f"当前模式：{project.name if project else '个人'}；拟切换至{target}。"
                            f"本次未执行，10 分钟内在此会话回复“确认”或“确认操作 {code}”。"
                            "也可回复“取消”。切换后请重发原任务。", waiting=True)

    def _local_goal_proposal(self, session_id, user_ref, command):
        if self.decision_agent is not None or discussion_request(command):
            return None
        if (GoalGateway._is_goal_request(command) or
                MemoryManagementGateway._is_memory_request(command) or
                command.startswith(_HANDOFF_PREFIX)):
            return None
        title = local_goal_title(command)
        if title is None:
            return None
        project = self.store.current(user_ref)
        preview = ControlApproval(self.store.db).preview(
            session_id, user_ref, "创建目标：" + title,
            project.project_id if project else None)
        if preview is None:
            return self._result("当前模式已变化；请重新提出目标。", waiting=True)
        code, target = preview
        return self._result(f"当前为{project.name if project else '个人模式'}。拟创建{target}。"
                            "本次未创建或启用复查；完成标准、期限、复查节奏及授权需另行明确。"
                            f"10 分钟内在此会话回复“确认”或“确认操作 {code}”。", waiting=True)

    def _natural_control(self, session_id, user_ref, text, project):
        if project is None:
            model = self.response_model
            if model is None or getattr(model, "provider", None) is None or not PersonalPrimaryAccess(self.store.db).active(
                    user_ref, route_key(model)):
                return None
        else:
            model = next((item for item in (self.project_model, self.planner_fallback)
                          if item is not None and callable(getattr(item, "complete_control_intent", None))
                          and self.store.model_access_active(
                              user_ref, project.project_id, project_model_identity(item))), None)
            if model is None:
                return None
        resolved = ControlIntent(self.store.db, model).resolve(
            user_ref, project.project_id if project else None, text)
        fallback_note = ""
        if resolved == "input_limit" and project:
            return self._result("项目意图模型输入超过模型限制；本次未执行。请缩小请求后重试。", waiting=True)
        if resolved == "provider_unavailable" and project:
            alternate = self.planner_fallback
            if (alternate is not None and project_model_identity(alternate) != project_model_identity(model)
                    and callable(getattr(alternate, "complete_control_intent", None))
                    and self.store.model_access_active(user_ref, project.project_id,
                                                       project_model_identity(alternate))):
                failed = model
                model = alternate
                resolved = ControlIntent(self.store.db, model).resolve(user_ref, project.project_id, text)
                fallback_note = (f"首选 {getattr(failed, 'provider_id', '未标明')}/{failed.model_id} "
                                 f"不可用，已按项目备用授权回落至 "
                                 f"{getattr(model, 'provider_id', '未标明')}/{model.model_id}。\n")
            if resolved == "input_limit":
                return self._result(fallback_note + "项目意图模型输入超过模型限制；本次未执行。"
                                    "请缩小请求后重试。", waiting=True)
            if resolved == "provider_unavailable":
                return self._result("项目意图模型提供方不可用；本次未执行。可稍后重试。", waiting=True)
        if resolved == "input_limit":
            return self._result("个人意图模型输入超过模型限制；本次未执行。请缩小请求后重试。", waiting=True)
        if resolved == "provider_unavailable":
            resolved = "unavailable"
        current = self.store.current(user_ref)
        if ((current.project_id if current else None) !=
                (project.project_id if project else None)):
            return self._result("当前模式已变化；请重新查询。", waiting=True)
        if project and not self.store.model_access_active(
                user_ref, project.project_id, project_model_identity(model)):
            return self._result("项目问答授权已变化；请重新查询。", waiting=True)
        if project is None and not PersonalPrimaryAccess(self.store.db).active(
                user_ref, route_key(model)):
            return self._result("个人问答授权已变化；请重新查询。", waiting=True)
        if resolved == "other" or resolved is None:
            return None
        if isinstance(resolved, tuple) and resolved[0] == "proposal":
            with transaction(self.store.db):
                current = self.store.current(user_ref)
                if ((current.project_id if current else None) !=
                        (project.project_id if project else None)):
                    return self._result("模式已变化；请重新提出操作。", waiting=True)
                if project and not self.store.model_access_active(
                        user_ref, project.project_id, project_model_identity(model)):
                    return self._result("项目问答授权已变化；请重新提出操作。", waiting=True)
                if project is None and not PersonalPrimaryAccess(self.store.db).active(
                        user_ref, route_key(model)):
                    return self._result("个人问答授权已变化；请重新提出操作。", waiting=True)
                preview = ControlApproval(self.store.db).preview(
                    session_id, user_ref, resolved[1],
                    project.project_id if project else None)
            if preview is None:
                if resolved[1].startswith("确认目标 "):
                    goal = GoalStore(self.store.db, project.project_id if project else None).get(
                        user_ref, resolved[1].rsplit(" ", 1)[-1])
                    if goal is not None:
                        missing = [name for field, name in (("success_criteria", "完成标准"),
                                   ("deadline_note", "期限"), ("review_rhythm", "复查节奏"))
                                   if not getattr(goal, field)]
                        if missing:
                            return self._result("请先补齐目标的" + "、".join(missing) +
                                                "；本次未确认。", waiting=True)
                if resolved[1].startswith("记录任务证据 "):
                    return self._result("当前 Task 不可登记用户证据；请核对 Goal 与 Task 状态，"
                                        "进行中或受阻后再提出。本次未记录。", waiting=True)
                if resolved[1].startswith("阻塞目标任务 "):
                    return self._result("当前 Task 不可标记受阻；请核对 Goal、Task 状态及原因。"
                                        "本次未修改。", waiting=True)
                return self._result("对象已变化；请重新提出操作。", waiting=True)
            code, target = preview
            mode = f"项目 {project.name}" if project else "个人模式"
            note = ("确认后只创建草稿；完成标准、期限、复查节奏和复查授权需另行明确。"
                    if resolved[1].startswith("创建目标：") else
                    "新 Task 默认必要，未完成会阻断 Goal 完成；只创建待办，不会自动执行。"
                    if resolved[1].startswith("创建目标任务 ") else
                    "Goal 修订需重新确认。"
                    if resolved[1].startswith("设置目标 ") else
                    "确认后仅登记用户陈述，不代表独立核验或 Task 完成。"
                    if resolved[1].startswith("记录任务证据 ") else "")
            return self._result(fallback_note + f"当前为{mode}。对象：{target}。我理解你要执行“{resolved[1]}”。"
                                + note + f"本次未修改；待确认操作将在 10 分钟后失效。回复“确认操作 {code}”"
                                "或在此会话回复“确认”以执行。CLI 请先预览该确认操作，"
                                "再带状态版本和请求 ID 确认。", waiting=True)
        if resolved == "mutation":
            if (project and re.search(r"Codex", text, re.I)
                    and re.search(r"执行|启动|运行|开始", text)
                    and re.search(r"交接|委派", text)):
                return self._result("此会话不会启动本机 Codex 子进程；请在绑定的本机 CLI "
                                    "核对已确认交接和 Git 工作树，生成执行预览后单独确认。"
                                    "本次未启动。", waiting=True)
            return self._result(fallback_note + "我理解你想更改状态或执行操作。请先核对当前模式及目标/任务详情，"
                                "再明确提出操作；本次未修改任何内容。", waiting=True)
        if resolved in ("ambiguous", "unavailable"):
            return self._result(fallback_note + "无法确定你指的是哪一个当前作用域的目标或任务；"
                                "请补充名称或短 ID，本次未执行。", waiting=True)
        result = self.interactive(session_id, user_ref, resolved, _resolved_read=True)
        return (TaskResult(result.task_id, result.state, fallback_note + result.text)
                if fallback_note else result)

    def _goal_dialogue(self, session_id, user_ref, command):
        if discussion_request(command):
            return None
        if (_PROJECT_GOAL.match(command) or command.startswith(_HANDOFF_PREFIX) or
                re.match(r"^(?:预览目标复查授权|确认目标复查授权|申请启用目标复查|停用目标复查|确认终止目标) ",command)):
            return None
        project=self.store.current(user_ref)
        model_available = (any(model is not None and callable(getattr(model,'complete_control_intent',None))
                               and self.store.model_access_active(user_ref,project.project_id,project_model_identity(model))
                               for model in (self.project_model,self.planner_fallback)) if project else
                           self.response_model is not None and getattr(self.response_model,'provider',None) is not None
                           and PersonalPrimaryAccess(self.store.db).active(user_ref,route_key(self.response_model)))
        if (model_available and not re.search(r"这个目标|该目标|刚才(?:那个|的)目标|(?:暂停|恢复|终止)它",command)
                and not re.fullmatch(r"(?:查看|看看)?(?:下一步(?:呢|做什么)?|证据材料|复查结果)",command)):
            return None  # Keep existing authorized model interpretation for named free-form requests.
        project_id=project.project_id if project else None
        resolved=GoalDialogue(self.store.db).resolve(session_id,user_ref,project_id,command)
        if resolved is None:
            return None
        if resolved[0]=='clarify':
            if len(resolved)==3:
                GoalDialogue(self.store.db).remember(session_id,user_ref,project_id,resolved[2])
            return self._result(resolved[1],waiting=True)
        if resolved[0]=='read':
            return self.interactive(session_id,user_ref,resolved[1],_resolved_read=True)
        GoalDialogue(self.store.db).remember(session_id,user_ref,project_id,resolved[2])
        preview=ControlApproval(self.store.db).preview(session_id,user_ref,resolved[1],project_id)
        if preview is None:
            return self._result('当前目标状态不支持该操作，或对象已变化；请先查看目标详情。本次未修改。',waiting=True)
        code,target=preview
        return self._result(f'拟执行“{resolved[1]}”。{target}。本次未修改；10分钟内在此会话回复“确认”或“确认操作 {code}”。'
                            'CLI仍须预览该确认操作，再使用原有状态版本与请求ID确认。',waiting=True)

    def interactive(self, session_id: str, user_ref: str, text: str, *,
                    _resolved_read=False) -> TaskResult:
        creating=re.fullmatch(r'创建目标[：:]\s*(.+)',text)
        if creating:
            self.harness.turns(session_id,user_ref)
            scope=self.store.current(user_ref)
            project_id=scope.project_id if scope else None
            before={g.goal_id for g in GoalStore(self.store.db,project_id).list(user_ref)}
        result=self._interactive(session_id,user_ref,text,_resolved_read=_resolved_read)
        if creating and result.state=='completed':
            scope=self.store.current(user_ref)
            if (scope.project_id if scope else None)==project_id:
                added=[g for g in GoalStore(self.store.db,project_id).list(user_ref)
                       if g.goal_id not in before and g.title==creating[1].strip()]
                if len(added)==1:
                    GoalDialogue(self.store.db).remember(session_id,user_ref,project_id,added[0].goal_id[:8])
        target=re.match(r"(?:目标详情|暂停目标|恢复目标|确认目标|确认终止目标|设置目标)\s*([0-9a-fA-F]{8})(?![0-9a-fA-F])",text)
        if result.state=='completed' and target:
            current=self.store.current(user_ref)
            GoalDialogue(self.store.db).remember(session_id,user_ref,current.project_id if current else None,target[1].lower())
        return self.codex.remember_detail(session_id,user_ref,text,result)

    def _confirmed_control(self,session_id,user_ref,approved):
        result=self.interactive(session_id,user_ref,approved,_resolved_read=True)
        if approved.startswith('终止目标 ') and result.state=='waiting_input':
            current=self.store.current(user_ref)
            final=ControlApproval(self.store.db).preview(session_id,user_ref,
                approved.replace('终止目标 ','确认终止目标 ',1),current.project_id if current else None)
            if final:
                return self._result(result.text+f'\n最终影响：{final[1]}。仍未终止；请在本会话再次回复“确认”或“确认操作 {final[0]}”。',waiting=True)
        from runtime.conversation.task_dialogue import TaskDialogue
        return TaskDialogue(self.store).applied(session_id,user_ref,approved,result)

    def _project_execution(self, session_id, user_ref, command, resolved_read):
        import json
        from runtime.scope.task_execution import ProjectTaskExecution
        project = self.store.current(user_ref)
        if project is None:
            return self._result("请先选择当前项目。", waiting=True)
        service = ProjectTaskExecution(self.store)
        try:
            if command.startswith("预览项目任务预算 "):
                task_id, raw = command[len("预览项目任务预算 "):].split("：",1)
                settings = json.loads(raw)
                data = service.preview_budget(user_ref,session_id,project.project_id,task_id,
                    settings["request"],self.project_model,settings["limits"])
            elif command.startswith("项目任务预算 "):
                data = service.budget_detail(user_ref,project.project_id,command.split(" ",1)[1])
            elif command.startswith(("确认项目任务预算 ", "撤回项目任务预算 ")):
                approval = ControlApproval(self.store.db)
                if not resolved_read:
                    with transaction(self.store.db):
                        preview = approval.preview(session_id,user_ref,command,project.project_id,canonical=True)
                        if not preview:
                            raise ValueError("预算预览已过期或状态改变")
                        if command != self.confirmed_command:
                            return self._result(f"预算影响预览：{preview[1]}。本次未授权模型；在本会话回复“确认”或“确认操作 {preview[0]}”。", waiting=True)
                        _, error = approval.claim(session_id,user_ref)
                        if error:
                            raise ValueError(error)
                bid = command.split(" ",1)[1]
                if command.startswith("确认"):
                    data = service.confirm_budget(user_ref,session_id,project.project_id,bid)
                else:
                    service.revoke_budget(user_ref,session_id,project.project_id,bid)
                    data = service.budget_detail(user_ref,project.project_id,bid)
            elif command.startswith("准备项目任务 "):
                task_id, raw = command[len("准备项目任务 "):].split("：", 1)
                data = service.prepare(user_ref, session_id, project.project_id, task_id, json.loads(raw), self.project_model)
            elif command.startswith("项目任务执行详情 "):
                data = service.detail(user_ref, project.project_id, command[len("项目任务执行详情 "):])
            elif command.startswith("取消项目任务执行 "):
                service.cancel(user_ref, project.project_id, command[len("取消项目任务执行 "):])
                return self._result("已取消未执行预览；未修改项目文件。")
            else:
                eid = command[len("执行项目任务 "):]
                approval = ControlApproval(self.store.db)
                if command == self.confirmed_command and not resolved_read:
                    with transaction(self.store.db):
                        if not approval.preview(session_id,user_ref,command,project.project_id,canonical=True):
                            raise ValueError("执行预览已过期或状态改变")
                        _, error = approval.claim(session_id,user_ref)
                        if error:
                            raise ValueError(error)
                elif not resolved_read:
                    preview = approval.preview(session_id,user_ref,command,project.project_id,canonical=True)
                    if not preview:
                        raise ValueError("执行预览已过期或状态改变")
                    return self._result(f"执行影响预览：{preview[1]}。本次未执行；10 分钟内在本会话回复“确认”或“确认操作 {preview[0]}”。", waiting=True)
                data = service.execute(user_ref,session_id,project.project_id,eid)
            return self._result(json.dumps(data,ensure_ascii=False))
        except (ValueError,TypeError,OSError,KeyError) as exc:
            return self._result(f"项目任务执行未完成：{exc}；请查询执行详情，UNKNOWN 不可重放。", waiting=True)
        except LLMClientError:
            return self._result("执行方案生成 UNKNOWN；未获得执行授权，未修改项目文件。", waiting=True)

    def _project_plan(self, session_id, user_ref, command, resolved_read):
        import json
        from runtime.scope.planning import ProjectPlanService
        project = self.store.current(user_ref)
        if project is None:
            return self._result("请先明确选择当前项目。", waiting=True)
        plans = ProjectPlanService(self.store)
        try:
            if command.startswith("开发计划详情 "):
                data = plans.detail(user_ref, project.project_id, command[len("开发计划详情 "):])
            elif command.startswith("取消开发计划 "):
                plans.cancel(user_ref, project.project_id, command[len("取消开发计划 "):])
                return self._result("已取消计划与其待确认操作；未创建 Goal／Task。")
            elif command.startswith("采用开发计划 "):
                plan_id = command[len("采用开发计划 "):]
                if not resolved_read and command != self.confirmed_command:
                    preview = ControlApproval(self.store.db).preview(session_id, user_ref, command, project.project_id, canonical=True)
                    if preview is None:
                        raise ValueError("计划或项目已变化，请重新生成并预览")
                    return self._result(f"完整计划及影响预览：{preview[1]}。10 分钟内在本会话回复“确认”或“确认操作 {preview[0]}”；可取消开发计划 {plan_id}。", waiting=True)
                data = plans.apply(user_ref, project.project_id, plan_id)
                return self._result("已创建 Goal／Task；未执行任务、未新增授权。\n" + json.dumps(data, ensure_ascii=False))
            elif command.startswith("修改开发计划 "):
                plan_id, raw = command[len("修改开发计划 "):].split("：", 1)
                request = json.loads(raw) if raw.strip().startswith("{") else {"requirement": raw.strip()}
                data = plans.revise(user_ref, project.project_id, plan_id, request, self.project_model)
            else:
                raw = command.split("：", 1)[1].strip()
                request = json.loads(raw) if raw.startswith("{") else {"requirement": raw}
                data = plans.generate(user_ref, project.project_id, request, self.project_model)
            note = ("已创建记录；tracking 为当前 Goal／Task 状态。" if data["status"] == "created" else
                    "未创建新的记录；可补充信息或修改开发计划，ready 后使用“采用开发计划 <plan_id>”预览并确认。")
            return self._result(json.dumps(data, ensure_ascii=False) + "\n" + note, waiting=data["status"] != "created")
        except (TypeError, ValueError) as exc:
            return self._result(f"开发计划未处理：{exc}。未创建新的 Goal／Task。", waiting=True)
        except LLMClientError:
            return self._result("规划模型暂不可用或输入输出超限；结果 UNKNOWN，未创建 Goal／Task。已有计划仍可查询。", waiting=True)

    def _project_file(self, session_id, user_ref, command, resolved_read):
        import json
        from runtime.scope.files import ProjectFileService
        project = self.store.current(user_ref)
        if project is None:
            return self._result("请先明确选择项目；项目根目录 UNKNOWN。", waiting=True)
        files = ProjectFileService(self.store)
        try:
            if command in ("取消项目文件导入", "拒绝项目文件导入"):
                with transaction(self.store.db):
                    self.store.db.execute("UPDATE natural_control_approvals SET status='expired' "
                        "WHERE user_ref=? AND session_id=? AND status='pending' AND command LIKE '导入项目文件资料 %'",
                        (user_ref, session_id))
                return self._result("已取消项目文件导入；原资料未修改。")
            if command.startswith("导入项目文件资料 "):
                read_id = command[len("导入项目文件资料 "):]
                if not resolved_read and command != self.confirmed_command:
                    preview = ControlApproval(self.store.db).preview(session_id, user_ref, command, project.project_id, canonical=True)
                    if preview is None:
                        raise ValueError("提取或文件已变化，请重新读取并预览")
                    return self._result(f"影响预览：{preview[1]}。10 分钟内在本会话回复“确认”或“确认操作 {preview[0]}”；可取消项目文件导入。", waiting=True)
                files.apply_import(user_ref, project.project_id, read_id)
                return self._result("已导入项目文件资料；未独立核验，保留来源与冲突。可查询当前项目上下文。")
            if command.startswith("读取项目文件 "):
                data = files.read(user_ref, project.project_id, command[len("读取项目文件 "):])
                return self._result(json.dumps(data, ensure_ascii=False))
            if command.startswith("列出项目文件 "):
                return self._result(json.dumps(files.listing(user_ref, project.project_id, command[len("列出项目文件 "):]), ensure_ascii=False))
            if command.startswith("项目文件问答："):
                request = json.loads(command[len("项目文件问答："):])
                if not isinstance(request, dict) or set(request) != {"path", "question"}:
                    raise ValueError("指定 path 与 question")
                path, question = request["path"], request["question"]
            elif command.startswith("理解项目文件 "):
                path, question = command[len("理解项目文件 "):], "提取项目目标、技术栈、约束和进展；缺失信息 UNKNOWN。"
            else:
                match = re.fullmatch(r"请根据 (\S+) 告诉我(.+)", command)
                path, question = match[1], match[2]
            data = files.understand(user_ref, project.project_id, path, question, self.project_model)
            if "listing" in data:
                return self._result(json.dumps(data, ensure_ascii=False))
            return self._result(f"文件依据整理（模型生成，未独立核验）：{data['response']}\n"
                f"依据：{data['relative_path']}｜SHA-256：{data['sha256']}｜读取：{data['read_at']}\n"
                f"提取预览：{json.dumps(data['facts'], ensure_ascii=False)}\n"
                f"尚未写入；可使用“导入项目文件资料 {data['read_id']}”预览影响后确认。")
        except (TypeError, ValueError) as exc:
            return self._result(f"项目文件未处理：{exc}。原资料未修改。", waiting=True)
        except LLMClientError:
            return self._result("文件模型暂不可用或输入超限；结果 UNKNOWN，未导入项目资料。仍可读取或列出文件。", waiting=True)

    def _interactive(self, session_id: str, user_ref: str, text: str, *,
                    _resolved_read=False) -> TaskResult:
        # Authenticate the inbound session before changing any durable scope.
        self.harness.turns(session_id, user_ref)
        command = text.strip().rstrip("。")
        if self.calendar_query is not None:
            calendar_result = self.calendar_query(user_ref, command)
            if calendar_result is not None:
                return calendar_result
        if not _resolved_read:
            command = confirmation_intent(command) or command
            if self.decision_agent:
                control=self.decision_agent.control(session_id,user_ref,command)
                if control is not None:return control
            execution = self.codex.resolve(session_id,user_ref,command)
            if execution is not None:
                if (execution.execution_context or {}).get('kind') == 'cancel_handoff':
                    return delegation.preview_cancel(
                        self.store, session_id, user_ref, execution, self._result)
                return execution
        if command.startswith('查看技术细节：'):
            from runtime.conversation.control_commands import command_kind
            actual=command.split('：',1)[1].strip()
            if command_kind(actual)!='read' or actual.startswith(('预览','准备','生成','修改','请为')):
                return self._result('技术详情只支持已有状态查询，不执行操作。',waiting=True)
            return self.interactive(session_id,user_ref,actual)
        if command in ('取消','取消本次操作','先不启用连续对话'):
            pending=self.store.db.execute("SELECT command FROM natural_control_approvals WHERE session_id=? "
                "AND user_ref=? AND status='pending'",(session_id,user_ref)).fetchone()
            if pending:
                ControlApproval(self.store.db).cancel(session_id,user_ref)
                from runtime.conversation.task_dialogue import TaskDialogue
                cancelled = TaskDialogue(self.store).cancel(session_id,user_ref)
                return cancelled or self._result('已取消本次操作，原状态没有改变。')
            from runtime.conversation.task_dialogue import TaskDialogue
            cancelled = TaskDialogue(self.store).cancel(session_id,user_ref)
            if cancelled:
                return cancelled
            return self._result('当前会话没有待确认的操作，本次没有修改。', waiting=True)
        if command in ('开启连续对话','预览会话上下文问答','停用连续对话','停用会话上下文问答') or command.startswith('启用会话上下文问答 '):
            return model_authorization.conversation_access(
                self.store, session_id, user_ref, command, _resolved_read, self.confirmed_command,
                self.project_model, self.response_model, self._result)
        if command in ('切换项目','进入项目'):
            names='、'.join(p.name for p in self.store.projects(user_ref) if p.status=='active') or '暂无项目'
            return self._result('项目指向尚未确认。候选：'+names+'。请告诉我项目名称；本次未切换。',waiting=True)
        if command in ("指令状态", "ASSISTANT 状态"):
            from runtime.harness.assistant_instructions import CHAPTERS, get_process_snapshot
            snapshot = get_process_snapshot()
            project = self.store.current(user_ref)
            mode = f"项目｜{project.name}（{project.project_id}）" if project else "个人"
            return self._result(f"ASSISTANT.md｜{snapshot.status}｜版本 {snapshot.version}\n"
                                f"SHA-256：{snapshot.sha256 or 'UNKNOWN'}\n"
                                f"摘要：{ '；'.join(CHAPTERS) if snapshot.status == 'READY' else 'UNKNOWN'}\n"
                                f"加载原因：{snapshot.reason or 'validated_fixed_snapshot'}\n当前上下文：{mode}")
        if command.startswith(("预览项目任务预算 ", "项目任务预算 ", "确认项目任务预算 ", "撤回项目任务预算 ", "准备项目任务 ", "执行项目任务 ", "项目任务执行详情 ", "取消项目任务执行 ")):
            return self._project_execution(session_id,user_ref,command,_resolved_read)
        if command.startswith(("生成开发计划：", "请为当前项目制定开发计划：", "修改开发计划 ", "开发计划详情 ", "采用开发计划 ", "取消开发计划 ")):
            return self._project_plan(session_id, user_ref, command, _resolved_read)
        if command.startswith(("读取项目文件 ", "列出项目文件 ", "理解项目文件 ", "项目文件问答：", "导入项目文件资料 ")) or command in ("取消项目文件导入", "拒绝项目文件导入") or re.fullmatch(
                r"请根据 (\S+) 告诉我(.+)", command):
            return self._project_file(session_id, user_ref, command, _resolved_read)
        if command == "当前项目上下文":
            project = self.store.current(user_ref)
            if project is None:
                return self._result("当前模式：个人；未选择项目。")
            context = ProjectContextBuilder(self.store).build(user_ref, project.project_id)
            context["project_profile"] = self.store.project_profile(user_ref, project.project_id)
            context["context_history"] = self.store.context_history(user_ref, project.project_id)
            context["project_progress"] = self.store.project_progress(user_ref, project.project_id)
            context["context_note"] = ("UNKNOWN 为缺少或未核验；expired 为已过期；conflict 为待确认冲突。"
                                       "项目资料是用户陈述，不改变 Goal/Task 权威进展及验收。"
                                       "来源更新时间为本地记录时间，不代表原文件修改时间。")
            return self._result(json.dumps(context, ensure_ascii=False))
        if command == "取消项目上下文更新":
            with transaction(self.store.db):
                changed = self.store.db.execute(
                    "UPDATE natural_control_approvals SET status='expired' WHERE session_id=? "
                    "AND user_ref=? AND status='pending' AND (command LIKE '更新项目上下文：%' "
                    "OR command LIKE '撤回项目上下文 %')", (session_id, user_ref)).rowcount
            return self._result("已取消项目上下文更新，资料未修改。" if changed else "本会话没有待确认的项目上下文更新。")
        if command.startswith(("更新项目上下文：", "撤回项目上下文 ")):
            project = self.store.current(user_ref)
            if project is None:
                return self._result("请先明确选择项目；本次未修改。", waiting=True)
            try:
                if not _resolved_read and command != self.confirmed_command:
                    preview = ControlApproval(self.store.db).preview(
                        session_id, user_ref, command, project.project_id, canonical=True)
                    if preview is None:
                        raise ValueError("无法核对更新影响")
                    return self._result(f"影响预览：{preview[1]}。本次未修改；10 分钟内在本会话回复"
                                        f"“确认操作 {preview[0]}”或“确认”；可回复“取消项目上下文更新”。", waiting=True)
                ref = self.store.apply_context(user_ref, project.project_id, command)
                return self._result(f"项目上下文已更新｜{ref}；历史保留。可查询“当前项目上下文”。")
            except (TypeError, ValueError) as exc:
                return self._result(f"项目上下文未修改：{exc}。", waiting=True)
        review_confirmation = re.fullmatch(r"确认目标复查授权 ([0-9a-fA-F]{8})", command)
        if review_confirmation and not _resolved_read:
            approval = ControlApproval(self.store.db)
            with transaction(self.store.db):
                # Only the CLI's already checked impact/state/exact confirmation
                # may establish a fresh claim in a new entry.
                if command == self.confirmed_command:
                    if not approval.preview(session_id, user_ref, command, None, canonical=True):
                        return self._result("授权已变化；请重新预览。", waiting=True)
                row = self.store.db.execute(
                    "SELECT command FROM natural_control_approvals WHERE session_id=? AND user_ref=? "
                    "AND status='pending'", (session_id, user_ref)).fetchone()
                if not row or row["command"] != command:
                    return self._result("当前会话没有此复查授权预览；请在本会话重新预览。", waiting=True)
                approved, error = approval.claim(session_id, user_ref, review_confirmation[1])
                if error:
                    return self._result(error, waiting=True)
                return self.interactive(session_id, user_ref, approved, _resolved_read=True)
        confirmation = re.fullmatch(
            r"确认操作\s*([0-9a-fA-F]{8})|确认|确认执行|好的，就这样", command)
        if confirmation and not _resolved_read:
            if needs_project_choice(self.store.db, session_id, user_ref):
                return self._result('项目指向尚未确认。请先告诉我想进入哪个项目，再确认切换。', waiting=True)
            with transaction(self.store.db):
                approved, error = ControlApproval(self.store.db).claim(
                    session_id, user_ref, confirmation[1])
                if error:
                    return self._result(error, waiting=True)
                if approved.startswith("执行项目任务 "):
                    execution_command = approved
                else:
                    return self._confirmed_control(session_id,user_ref,approved)
            return self.interactive(session_id,user_ref,execution_command,_resolved_read=True)
        if not _resolved_read:
            from runtime.conversation.task_dialogue import TaskDialogue
            explicit_task=TaskDialogue.explicit_request(command)
            task_proposal = (TaskDialogue(self.store).resolve(session_id,user_ref,command)
                             if self.decision_agent is None or explicit_task else None)
            if task_proposal is not None:
                return task_proposal
            if _MODE_QUESTION.fullmatch(command):
                return self.interactive(session_id, user_ref, "当前模式", _resolved_read=True)
            mode_proposal = self._local_mode_proposal(session_id, user_ref, command)
            if mode_proposal is not None:
                return mode_proposal
            if (_SCOPE_WRITE.match(command)
                    and command != (self.confirmed_command or '').strip().rstrip('。')):
                with transaction(self.store.db):
                    current = self.store.current(user_ref)
                    project_id = current.project_id if current else None
                    repeated = self._pending_scope_notice(session_id, user_ref, command, project_id)
                    if repeated is not None:
                        return repeated
                    preview = ControlApproval(self.store.db).preview(
                        session_id, user_ref, command, project_id, canonical=True)
                if preview is None:
                    return self._result("无法核对操作影响或项目；请检查指令并重新预览。", waiting=True)
                return self._result(f"影响预览：{preview[1]}。尚未执行；请在本会话回复"
                                    f"“确认操作 {preview[0]}”。10 分钟内有效，也可回复“取消”。", waiting=True)
            review_preview = re.fullmatch(r"预览目标复查授权 [0-9a-fA-F]{8}", command)
            if review_preview and self.store.current(user_ref) is None:
                with transaction(self.store.db):
                    result = self.agent.interactive(session_id, user_ref, command)
                    code = re.search(r"确认目标复查授权 ([0-9a-f]{8})", result.text)
                    if code:
                        ControlApproval(self.store.db).preview(session_id, user_ref,
                            "确认目标复查授权 " + code[1], None, canonical=True)
                    return result
            if GoalGateway._is_goal_request(command) and command != self.confirmed_command:
                from runtime.conversation.control_commands import command_kind
                if command_kind(command) == "write":
                    current = self.store.current(user_ref)
                    project_id = current.project_id if current else None
                    approvals = ControlApproval(self.store.db)
                    preview = approvals.preview(session_id, user_ref, command, project_id)
                    if preview is None:
                        preview = approvals.preview(session_id, user_ref, command, project_id, canonical=True)
                    if preview is None:
                        return self._result("无法核对操作影响或对象；请检查指令并重新预览。", waiting=True)
                    return self._result(f"影响预览：{preview[1]}。尚未执行；请在本会话回复“确认操作 {preview[0]}”。", waiting=True)
            joined = re.fullmatch(r"(委派详情|核验委派回执)([0-9a-fA-F]{8})", command)
            if joined:
                return self.interactive(session_id, user_ref,
                                        f"{joined[1]} {joined[2]}", _resolved_read=True)
            dialogue=self._goal_dialogue(session_id,user_ref,command)
            if dialogue is not None:
                return dialogue
            goal_proposal = self._local_goal_proposal(session_id, user_ref, command)
            if goal_proposal is not None:
                return goal_proposal
        if (not _resolved_read and re.search(r"项目", command)
                and re.search(r"模型|提供方", command)
                and re.search(r"状态|可用|哪些|哪两个|是什么|什么|哪个|情况|查看|看看", command)
                and not re.search(r"预览|确认|停用|切换|设置|更改|修改|最近|上次|路由|调用记录", command)):
            return model_authorization.resolve_project_model_status(
                self.store, session_id, user_ref, self.interactive, self._result)
        if (not _resolved_read and re.search(r"模型|提供方", command)
                and re.search(r"最近|上次|路由|调用记录", command)
                and not re.search(r"授权|预览|停用|确认|切换", command)):
            return model_authorization.resolve_recent_routes(
                self.store, session_id, user_ref, command, self.interactive, self._result)
        if not _resolved_read and not _PROJECT_GOAL.match(command) and re.search(r"目标|任务", command) and re.search(
                r"状态|进度|进展|情况|详情|怎么样|如何|完成标准|证据|下一步|交付|产物", command) and not re.search(
                r"为什么|为何|解释|原因|怎么理解", command) and not re.search(
                r"创建|改|设置|标记|开始|取消|删除|写入|添加|移除|记录|登记|提交|上传|撤回|驳回|退回|拒绝|确认(?:完成|终止|取消|执行|任务委派|操作)|暂停|恢复|终止|更新|复查", command):
            ids = re.findall(r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}(?![0-9a-fA-F])", command)
            if len(ids) == 1:
                project = self.store.current(user_ref)
                goals = GoalStore(self.store.db, project.project_id if project else None)
                try:
                    goal = goals.get(user_ref, ids[0].lower())
                    task = GoalTaskStore(self.store.db, goals).get(user_ref, ids[0].lower())
                except ValueError:
                    goal = task = None
                if (goal is None) != (task is None):
                    detail = ("目标详情 " if goal else "目标任务详情 ") + ids[0].lower()
                    return self.interactive(session_id, user_ref, detail, _resolved_read=True)
        project = self.store.current(user_ref)
        project_model_available = bool(project and any(
            model is not None and self.store.model_access_active(
                user_ref, project.project_id, project_model_identity(model))
            for model in (self.project_model, self.planner_fallback)))
        if (not _resolved_read and not _PROJECT_GOAL.match(command)
                and not project_model_available
                and not discussion_request(command)
                and not re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}(?![0-9a-fA-F])", command)
                and not re.search(r"创建|新增|添加|完成|取消|删除|修改|设置|登记|提交|上传|撤回|暂停|恢复|切换|进入", command)):
            other_project = bool(re.search(r"(?:其他|别的|另一个)项目", command)) or any(
                item.project_id != (project.project_id if project else None)
                and any(re.search(r"项目\s*" + re.escape(label) + r"|" +
                                  re.escape(label) + r"\s*项目", command)
                        for label in _project_labels(item))
                for item in self.store.projects(user_ref))
            if not other_project:
                if (re.search(r"任务|待办", command)
                        and re.search(r"哪些|什么|列|清单|列表|看看|多少", command)):
                    return self.interactive(session_id, user_ref, "列出当前任务", _resolved_read=True)
                if (project and re.search(r"项目", command)
                        and re.search(r"进展|进度|整体状态|下一步", command)):
                    return self.interactive(session_id, user_ref, "项目进展", _resolved_read=True)
        model_can_classify_handoff = bool(project and any(
            model is not None and callable(getattr(model, "complete_control_intent", None))
            and self.store.model_access_active(
                user_ref, project.project_id, project_model_identity(model))
            for model in (self.project_model, self.planner_fallback)))
        if (not _resolved_read and not model_can_classify_handoff
                and not command.startswith(_HANDOFF_PREFIX)
                and re.search(r"交接|委派|交付", command) and re.search(
                r"状态|进度|进展|情况|详情|怎么样|如何|结果|回传|回执", command) and not re.search(
                r"为什么|为何|解释|原因|怎么理解", command) and not re.search(
                r"执行|启动|运行|取消|撤回|登记|驳回|退回|拒绝|不接受|不认可|提交|更新|修改|改成", command)):
            ids = re.findall(r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}(?![0-9a-fA-F])", command)
            if project and not ids and re.search(r"交接|委派|Codex|Claude|Agent", command, re.I):
                ids = delegation.available_handoff_ids(self.store, user_ref, project)
            if project and len(ids) == 1 and AgentRouter(self.store.db).detail(
                    user_ref, project.project_id, ids[0].lower()):
                return delegation.open_handoff_detail(
                    session_id, user_ref, command, ids, self.interactive)
        execution_request = _CODEX_EXECUTION_REQUEST.fullmatch(command)
        execution_ids = re.findall(r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}(?![0-9a-fA-F])", command)
        execution_intent = bool(execution_request) or (
            bool(re.search(r"Codex", command, re.I))
            and bool(re.search(r"交接|委派", command))
            and bool(re.search(r"执行|启动|运行|开始", command))
            and not re.search(r"不要|先不|暂不|取消|停止|暂停|为何|为什么|是否|能否|怎样|如何|何时|状态|结果", command)
            and len(execution_ids) <= 1)
        control_language = control_request(command)
        if self.natural_only and not _resolved_read and not execution_intent and (self.dialogue is None or control_language):
            project = self.store.current(user_ref)
            resolved = self._natural_control(session_id, user_ref, command, project)
            if resolved is not None:
                return resolved
            if project is None or not any(
                    model is not None and self.store.model_access_active(
                        user_ref, project.project_id, project_model_identity(model))
                    for model in (self.project_model, self.planner_fallback)):
                return self._result("无法将请求确认成当前作用域的只读查询；本次未执行。",
                                    waiting=True)
        if command == "研究来源授权":
            if self.store.current(user_ref) is not None:
                return self._result("请先进入个人模式查看研究来源授权。", waiting=True)
            grants = ResearchSourceAccess(self.store.db).active(user_ref)
            return self._result("当前有效 AI Research 来源 Grant：" +
                                ("、".join(grants) if grants else "无") +
                                "。仅固定来源只读访问；自动复查还需 Goal 单独授权。")
        if command == "预览研究来源授权":
            if self.store.current(user_ref) is not None:
                return self._result("请先进入个人模式；未授权研究来源。", waiting=True)
            access = ResearchSourceAccess(self.store.db)
            code = access.preview(user_ref)
            sources = "、".join(f"{source.name}（{source.endpoint}）"
                               for source in access.catalog.sources)
            return self._result(
                f"拟授权本人固定研究来源只读搜索与读取：{sources}。"
                "期限 90 天；不授予通知、写入、模型外发或自动复查权限。"
                "外部来源访问可能产生网络流量；十分钟内回复"
                f"“确认研究来源授权 {code}”以启用；可随时停用。", waiting=True)
        if command.startswith("确认研究来源授权 "):
            code = command[len("确认研究来源授权 "):].strip().lower()
            grant_id = (ResearchSourceAccess(self.store.db).confirm(user_ref, code)
                        if self.store.current(user_ref) is None else None)
            return self._result(
                f"AI Research 来源授权已生效；Grant ID：{grant_id}。复查仍需单独授权。"
                if grant_id else "模式、授权码或有效期不符合要求；请重新预览。",
                waiting=not grant_id)
        if command == "停用研究来源授权":
            count = ResearchSourceAccess(self.store.db).disable(user_ref)
            return self._result("已停用研究来源授权；后续来源调用与自动复查将受阻。"
                                if count else "没有可停用的研究来源授权。", waiting=not count)
        if command == "最近模型路由":
            return model_authorization.recent_routes(self.store, user_ref, self._result)
        if command == "规划模型":
            return model_authorization.planning_status(
                self.store, user_ref, self.planner_model, self.planner_fallback, self._result)
        if command == "预览独立规划授权":
            return model_authorization.preview_planning_access(
                self.store, user_ref, self.planner_fallback, self._result)
        if command.startswith("确认独立规划授权 "):
            return model_authorization.confirm_planning_access(
                self.store, user_ref, command, self.planner_fallback, self._result)
        if command == "停用独立规划模型":
            return model_authorization.disable_planning_access(self.store, user_ref, self._result)
        if command in ("默认规划模型 本地", "默认规划模型 独立"):
            return model_authorization.select_planning_default(
                self.store, user_ref, command, self.planner_fallback, self._result)
        if command == "首选问答授权":
            return model_authorization.primary_response_status(
                self.store, user_ref, self.response_model, self._result)
        if command == "预览首选问答授权":
            return model_authorization.preview_primary_response_access(
                self.store, user_ref, self.response_model, self._result)
        if command.startswith("确认首选问答授权 "):
            return model_authorization.confirm_primary_response_access(
                self.store, user_ref, command, self.response_model, self._result)
        if command == "停用首选问答授权":
            return model_authorization.disable_primary_response_access(
                self.store, user_ref, self._result)
        if command == "回答模型":
            return model_authorization.response_status(
                self.store, user_ref, self.planner_model, self.planner_fallback, self._result)
        if command == "预览独立回答授权":
            return model_authorization.preview_response_access(
                self.store, user_ref, self.planner_fallback, self._result)
        if command.startswith("确认独立回答授权 "):
            return model_authorization.confirm_response_access(
                self.store, user_ref, command, self.planner_fallback, self._result)
        if command == "停用独立回答模型":
            return model_authorization.disable_response_access(self.store, user_ref, self._result)
        if command in ("默认回答模型 本地", "默认回答模型 独立"):
            return model_authorization.select_response_default(
                self.store, user_ref, command, self.planner_fallback, self._result)
        if command.startswith("用独立模型规划："):
            return model_authorization.use_independent_planning(
                self.store, session_id, user_ref, command, self.planner_fallback, self.agent,
                self._result)
        if command.startswith("用独立模型回答："):
            return model_authorization.use_independent_response(
                self.store, session_id, user_ref, command, self.planner_fallback, self.agent,
                self._result)
        if command == "模型路径":
            return model_authorization.fallback_status(
                self.store, user_ref, self.planner_model, self.planner_fallback, self._result)
        if command == "停用规划备用模型":
            return model_authorization.disable_fallback_access(self.store, user_ref, self._result)
        if command == "预览规划备用模型":
            return model_authorization.preview_fallback_access(
                self.store, user_ref, self.planner_fallback, self._result)
        if command.startswith("确认规划备用模型 "):
            return model_authorization.confirm_fallback_access(
                self.store, user_ref, command, self.planner_fallback, self._result)
        if command == "当前模式":
            current = self.store.current(user_ref)
            return self._result(f"当前模式：项目｜{current.name}（{current.project_id[:8]}；{'敏感' if current.sensitivity == 'sensitive' else '普通'}）" if current
                                else "当前模式：个人")
        if command == "列出项目":
            projects = self.store.projects(user_ref)
            return self._result("项目：\n" + "\n".join(
                f"{p.project_id[:8]}｜{p.name}｜{'已归档' if p.status == 'archived' else '活跃'}｜{'敏感' if p.sensitivity == 'sensitive' else '普通'}"
                for p in projects) if projects else "暂无项目。")
        if command.startswith("创建项目：") or command.startswith("创建项目:"):
            name = command.split("：", 1)[-1] if "：" in command else command.split(":", 1)[-1]
            try:
                project = self.store.create(user_ref, name)
            except (ValueError, sqlite3.IntegrityError):
                return self._result("项目名称需唯一，且不超过 80 字。", waiting=True)
            return self._result(f"已创建项目 {project.name}（{project.project_id[:8]}）。请说“进入项目 {project.project_id[:8]}”选择。")
        if command == "进入个人模式":
            self.store.select(user_ref, None)
            return self._result("当前模式：个人。")
        project_id_command = re.fullmatch(r"进入项目\s*([0-9a-fA-F]{8})", command)
        if command.startswith("进入项目 ") or project_id_command:
            reference = (project_id_command[1].lower() if project_id_command
                         else command[len("进入项目 "):].strip())
            project = self._project(user_ref, reference)
            if project is None or project.status != "active":
                return self._result("项目不明确或已归档；请先说“列出项目”，再指定项目 ID。", waiting=True)
            self.store.select(user_ref, project.project_id)
            return self._result(f"当前模式：项目｜{project.name}（{project.project_id[:8]}；{'敏感' if project.sensitivity == 'sensitive' else '普通'}）。")
        if command in ("标记当前项目敏感", "恢复当前项目普通"):
            current = self.store.current(user_ref)
            if current is None:
                return self._result("请先进入项目。", waiting=True)
            sensitivity = "sensitive" if command == "标记当前项目敏感" else "standard"
            changed = self.store.set_sensitivity(user_ref, current.project_id, sensitivity)
            if not changed:
                return self._result("当前项目已经处于该状态；请求未执行。", waiting=True)
            return self._result("当前项目已标记敏感；模型问答授权已停用，待执行委派已取消。本地 Codex 执行器在下一次状态检查时尝试停止。"
                                if sensitivity == "sensitive" else
                                "当前项目已恢复普通；使用模型问答须重新预览并授权。")
        if command.startswith("归档项目 "):
            project = self._project(user_ref, command[len("归档项目 "):].strip())
            if project is None or project.status != "active":
                return self._result("请指定唯一的活跃项目 ID。", waiting=True)
            self.store.archive(user_ref, project.project_id)
            current = self.store.current(user_ref)
            mode = f"项目｜{current.name}" if current else "个人"
            return self._result(f"项目 {project.name} 已归档；历史资料仍可查询。当前模式：{mode}。")

        if command.startswith("查看归档项目记忆 "):
            return archive_queries.list_memories(
                self.store, user_ref, command, self._project, self._result)
        if command.startswith("查看归档项目决策版本 "):
            return archive_queries.decision_versions(
                self.store, user_ref, command, self._project, self._result)
        if command.startswith("查看归档项目目标 "):
            return archive_queries.list_goals(
                self.store, user_ref, command, self._project, self._result)
        if command.startswith("查看归档项目目标详情 "):
            return archive_queries.goal_detail(
                self.store, user_ref, command, self._project, self._result)
        if command.startswith("查看归档项目任务详情 "):
            return archive_queries.task_detail(
                self.store, user_ref, command, self._project, self._result)
        project = self.store.current(user_ref)
        if re.fullmatch(r"[0-9a-fA-F]{8}", command):
            selected = self._project(user_ref, command.lower())
            if selected is not None and selected.status == "active":
                return self._result(
                    f"要进入项目 {selected.name}，请发送完整指令“进入项目 {selected.project_id[:8]}”；"
                    "仅发送项目 ID 不会切换模式，本次未执行。", waiting=True)
        if execution_intent:
            return delegation.execution_status(
                self.store, user_ref, project, execution_ids, self._result)
        if self.decision_agent is not None and not _PROJECT_GOAL.match(command) and not command.startswith(_HANDOFF_PREFIX):
            result = self.decision_agent.interactive(session_id, user_ref, text)
            decision = result.execution_context or {}
            if decision.get('kind') == 'agent_decision' and decision.get('decision') == 'codex':
                return delegation.propose_codex_task(
                    self.store, self.codex, session_id, user_ref, command, decision)
            return result
        if project is None:
            if command.startswith(_HANDOFF_PREFIX):
                return self._result("仅当前项目的 Goal Task 可建立人工转交；请求未执行。", waiting=True)
            if GoalGateway._is_goal_request(command):
                result = self.agent.interactive(session_id, user_ref, text)
                if result.state != "waiting_input":
                    return result
                natural = self._natural_control(session_id, user_ref, command, None)
                return natural or result
            if MemoryManagementGateway._is_memory_request(command):
                if memory_scope_conflict(command, False):
                    return self._result("这看起来是项目记忆；请先进入对应项目再核对。"
                                        "个人记忆未修改。", waiting=True)
                return self.agent.interactive(session_id, user_ref, text)
            if control_language or (self.dialogue is None and re.search(r"目标|任务|证据|核验|进度|完成标准|里程碑|模式|项目|路由|交接|委派|记忆|偏好|记得|依据|编码工具|Agent|Codex|Claude|暂停|恢复|终止|取消|撤回|持续|未来|计划|打算|每周|每天|想要", command, re.I)):
                result = self._natural_control(session_id, user_ref, command, None)
                if result is not None:
                    return result
            return self.agent.interactive(session_id, user_ref, text)
        if command.startswith(_HANDOFF_PREFIX):
            router = AgentRouter(self.store.db)
            match = _ROUTE_ADVICE.fullmatch(command)
            if match:
                return delegation.route_advice(router, user_ref, project, match, self._result)
            match = _HANDOFF_PREVIEW.fullmatch(command)
            if match:
                return delegation.preview_handoff(router, user_ref, project, match, self._result)
            match = _HANDOFF_CONFIRM.fullmatch(command)
            if match:
                return delegation.confirm_handoff(router, user_ref, project, match, self._result)
            match = _HANDOFF_RETURN.fullmatch(command)
            if match:
                return delegation.record_return(router, user_ref, project, match, self._result)
            match = _HANDOFF_VERIFY.fullmatch(command)
            if match:
                return delegation.verify_return(router, user_ref, project, match, self._result)
            match = _HANDOFF_REJECT.fullmatch(command)
            if match:
                return delegation.reject_return(router, user_ref, project, match, self._result)
            from runtime.router.artifacts import AgentArtifactStore
            artifacts = AgentArtifactStore(self.store.db)
            match = _ARTIFACT_REGISTER.fullmatch(command)
            if match:
                return delegation.register_artifact(
                    artifacts, user_ref, project, match, self._result)
            match = _ARTIFACT_REVIEW.fullmatch(command)
            if match:
                return delegation.review_artifact(artifacts, user_ref, project, match, self._result)
            match = _ARTIFACT_RETRACT.fullmatch(command)
            if match:
                return delegation.retract_artifact(
                    artifacts, user_ref, project, match, self._result)
            match = _HANDOFF_RECEIPT.fullmatch(command)
            if match:
                return delegation.verify_handoff_receipt(
                    self.store, router, user_ref, project, match, self._result)
            match = _HANDOFF_DETAIL.fullmatch(command)
            if match:
                return delegation.handoff_detail(
                    self.store, router, user_ref, project, match, self._result)
            match = _HANDOFF_CANCEL.fullmatch(command)
            if match:
                return delegation.cancel_handoff(router, user_ref, project, match, self._result)
            return self._result("委派指令不完整；请求未执行。", waiting=True)
        if command == "项目问答模型":
            return model_authorization.project_response_status(
                self.store, user_ref, project, self.project_model, self.planner_fallback,
                self._result)
        if command in ("预览项目问答授权", "预览项目问答授权 独立"):
            return model_authorization.preview_project_response_access(
                self.store, user_ref, project, command, self.project_model, self.planner_fallback,
                self._result)
        if command.startswith("确认项目问答授权 "):
            return model_authorization.confirm_project_response_access(
                self.store, user_ref, project, command, self.project_model, self.planner_fallback,
                self._result)
        if command == "停用项目问答":
            return model_authorization.disable_project_response_access(
                self.store, user_ref, project, self._result)
        versions = _MEMORY_VERSIONS.fullmatch(command)
        if versions:
            return project_memory.decision_versions(
                self.store, user_ref, project, versions, self._result)
        purge = _PURGE_MEMORY.fullmatch(command)
        if purge:
            return project_memory.delete_memory(self.store, user_ref, project, purge, self._result)
        if command.startswith("列出项目记忆"):
            return project_memory.list_memories(
                self.store, user_ref, project, command, self._result)
        match = _PROJECT_MEMORY.fullmatch(command)
        if match:
            return project_memory.save_memory(
                self.store, user_ref, project, command, match, self._result)
        match = _CHANGE_MEMORY.fullmatch(command)
        if match:
            return project_memory.correct_memory(self.store, user_ref, project, match, self._result)
        match = _DELETE_MEMORY.fullmatch(command)
        if match:
            return project_memory.withdraw_memory(
                self.store, user_ref, project, match, self._result)
        natural_withdraw = re.fullmatch(r"(?:忘掉|忘记|别再记(?:住)?)(.+)", command)
        natural_correct = re.fullmatch(
            r"(?:把|将)(.+?(?:决策|知识|记忆))(?:改成|改为|更正为)(.+)", command) or previous_memory_correction(command)
        if natural_withdraw or natural_correct:
            return project_memory.change_by_description(
                self.store, user_ref, project, command, natural_withdraw, natural_correct, self._result)
        if command.startswith("查看当前依据"):
            query = command[len("查看当前依据"):].lstrip("：: ")
            return self._result(ProjectContextBuilder(self.store).describe(
                user_ref, project.project_id, query))
        if _PROJECT_GOAL.match(command):
            goals = GoalStore(self.store.db, project.project_id)
            project_gateway = GoalGateway(
                self.agent, goals, GoalTaskStore(self.store.db, goals),
                GoalReviewStore(self.store.db, goals), GoalProgressStore(self.store.db, goals),
                GoalPersonalTaskLinks(self.store.db, goals))
            result = project_gateway.interactive(session_id, user_ref, command)
            return TaskResult(result.task_id, result.state,
                              f"项目｜{project.name}\n{result.text}")
        if not self.natural_only and (self.dialogue is None or control_language):
            result = self._natural_control(session_id, user_ref, command, project)
            if result is not None:
                return result
        if GoalGateway._is_goal_request(command):
            return self._result("项目模式尚未启用自动复查授权、个人提醒关联或该目标操作；请求未执行。",
                                waiting=True)
        if MemoryManagementGateway._is_memory_request(command):
            return self._result("请先进入个人模式管理个人记忆；当前项目未读取或修改个人记忆。",
                                waiting=True)
        models, seen = [], set()
        for model in (self.project_model, self.planner_fallback):
            identity = project_model_identity(model) if model is not None else None
            if (identity and identity not in seen and self.store.model_access_active(
                    user_ref, project.project_id, identity)):
                models.append(model)
                seen.add(identity)
        failed_model = None
        for selected_model in models:
            try:
                response = (self.dialogue.project_answer(session_id,user_ref,project.project_id,selected_model,command)
                            if self.dialogue else ProjectResponder(self.store, selected_model).answer(
                                user_ref, project.project_id, command))
            except ProjectContextIncomplete:
                return self._result("匹配的关键项目依据超过当前上下文范围；请缩小查询后重试。", waiting=True)
            except AssistantInstructionError:
                return self._result("ASSISTANT.md 加载失败，模型调用已阻断；请查询指令状态。", waiting=True)
            except LLMInputError:
                return self._result("项目问答模型输入超过模型限制；本次未回答。请缩小请求后重试；"
                                    "最近模型路由可查原因。", waiting=True)
            except LLMClientError:
                failed_model = selected_model
                continue
            except Exception:
                return self._result("项目问答输出或依据未通过核验；本次未回答。可查看当前依据或最近模型路由。",
                                    waiting=True)
            fallback = (f"首选 {getattr(failed_model, 'provider_id', '未标明')}/{failed_model.model_id} "
                        "不可用，已按项目备用授权回落；" if failed_model else "")
            return self._result(
                f"项目｜{project.name}｜{fallback}问答模型 "
                f"{getattr(selected_model, 'provider_id', '未标明')}/{selected_model.model_id}\n{response}")
        if failed_model is not None:
            return self._result(
                f"项目问答模型 {getattr(failed_model, 'provider_id', '未标明')}/{failed_model.model_id} "
                "提供方不可用；本次未回答。可稍后重试或查看当前依据；最近模型路由可查原因。",
                waiting=True)
        return self._result(
            f"当前模式：项目｜{project.name}。当前项目没有已授权且可用的问答模型，"
            "这条请求未执行。可说“项目问答模型”查看状态，或先“查看当前依据”。", waiting=True)










