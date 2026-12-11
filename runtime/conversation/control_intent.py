"""Scoped control intent resolution; model output never performs an action."""

import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.memory.service import _SENSITIVE
from runtime.model_errors import LLMClientError, LLMInputError


def local_goal_title(text):
    clean = text.strip().rstrip("。")
    if (not 1 <= len(clean) <= 80 or _SENSITIVE.search(clean)
            or (re.search(r"任务|待办", clean) and
                re.search(r"加|创建|新建|安排|拆|列为", clean))
            or any(mark in clean for mark in "?？")
            or re.search(r"暂停|恢复|终止|取消|删除|撤回|改成|修改|调整", clean)):
        return None
    if (re.search(r"未来|接下来|长期|持续|每周|每月|每天|两周|一周|季度|目标|计划|打算", clean)
            and re.search(r"整理|学习|推进|完成|培养|坚持|跟踪|回顾|积累", clean)):
        return clean
    return None


class GoalDialogue:
    """Local Goal references and bounded interpretation; writes still need ControlApproval."""
    def __init__(self, db):
        self.db = db

    def remember(self, session, user, project, short_id):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_dialogue_focus'").fetchone():
            return  # Older schema is still used by historical migration tests.
        if not self.db.execute("SELECT 1 FROM harness_sessions WHERE session_id=? AND user_ref=?",(session,user)).fetchone():
            return
        from runtime.cli.state import control_revision
        from runtime.database.repositories import transaction
        goal = GoalStore(self.db, project).get(user, short_id)
        if goal is None:
            return
        with transaction(self.db):
            old = self.db.execute("SELECT goal_id FROM goal_dialogue_focus WHERE session_id=? AND user_ref=?",
                                   (session,user)).fetchone()
            pending = self.db.execute("SELECT command FROM natural_control_approvals WHERE session_id=? AND user_ref=? "
                                       "AND status='pending'", (session,user)).fetchone()
            target = re.search(r"(?:暂停目标|恢复目标|终止目标|确认终止目标|设置目标|确认目标) ([0-9a-f]{8})",
                               pending[0]) if pending else None
            if (old and old[0] != goal.goal_id) or (target and target[1] != goal.goal_id[:8]):
                self.db.execute("UPDATE natural_control_approvals SET status='expired' WHERE session_id=? AND user_ref=? "
                                "AND status='pending'", (session,user))
            self.db.execute("INSERT INTO goal_dialogue_focus VALUES (?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                            "project_id=excluded.project_id,goal_id=excluded.goal_id,goal_revision=excluded.goal_revision,"
                            "state_revision=excluded.state_revision,expires_at=excluded.expires_at",
                            (session,user,project,goal.goal_id,goal.revision,control_revision(self.db,user),
                             (datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat()))

    def resolve(self, session, user, project, text):
        from runtime.cli.state import control_revision
        if len(text)>500 or _SENSITIVE.search(text):
            return None
        if re.fullmatch(r"(?:请)?(?:我(?:现在)?有哪些|有哪些|看看我的|查看我的|列一下我的|列出我的)目标(?:列表|清单)?[？?]?",text):
            return 'read','列出目标',None
        goals = GoalStore(self.db,project).list(user)
        ids = {x.lower() for x in re.findall(r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8})(?![0-9a-fA-F])",text)}
        named = [g for g in goals if len(g.title)>=3 and g.title in text]
        intent_text=text
        for goal in named:
            intent_text=intent_text.replace(goal.title,' '*len(goal.title))
        if re.search(r"归档|记忆|决策|委派|交接|任务",intent_text) and not re.search(r"这个目标|该目标|刚才(?:那个|的)目标",text):
            return None  # Existing object-specific routers own these references.
        pronoun = bool(re.search(r"这个目标|该目标|刚才(?:那个|的)目标|(?:暂停|恢复|终止)它",text) or
                       re.fullmatch(r"(?:查看|看看)?(?:下一步(?:呢|做什么)?|证据材料|复查结果)",text))
        bare = bool(re.fullmatch(r"继续(?:吧|一下)?",text))
        query = bool(re.search(r"状态|进度|进展|阻碍|卡住|下一步|材料|证据|复查|怎么样|情况|查询|看看|查看",intent_text))
        edit_pattern=r"(名称|完成标准|期限|复查节奏)(?:改成|改为|调整为|设为|设置为)[：:]?"
        edit = re.search(edit_pattern,intent_text)
        action_text=intent_text[:edit.start()] if edit else intent_text
        pause = bool(re.search(r"暂停|先停一下|停一停",action_text))
        resume = bool(re.search(r"恢复",action_text))
        terminate = bool(re.search(r"终止|不再跟进",action_text))
        onward = bool(re.search(r"继续|推进",action_text))
        confirm_goal = bool(re.match(r"^(?:请|帮我)?确认(?:一下)?",action_text) and not query
                            and not re.search(r"完成|终止|取消",action_text))
        unsupported=bool(re.search(r"删除|撤回|取消|(?:把|将).*(?:完成|完结)|^(?:请|帮我)?(?:完成|结束)",action_text))
        if not (named or pronoun or bare or '目标' in text or
                any(g.goal_id in ids or g.goal_id[:8] in ids for g in goals)):
            return None
        if not (query or pause or resume or terminate or onward or edit or unsupported or confirm_goal):
            return None
        clarify = lambda message: ("clarify",message)
        if unsupported:
            return clarify("请先核对具体操作；Goal完成须经过标准、Task、Evidence及最终确认，不能凭一句话完成或删除目标。本次未执行。")
        if bare:
            return clarify("请说明要继续哪个目标，以及是查看下一步、恢复暂停目标还是请求复查；本次未执行。")
        if (sum((pause,resume,terminate,bool(edit),confirm_goal))>1 or len(re.findall(edit_pattern,intent_text))>1 or
                ((pause or resume or terminate or edit or confirm_goal) and re.search(r"任务|交接|委派",action_text)) or
                ((pause or resume or terminate or edit or confirm_goal) and re.search(r"不要|先别|暂不|能否|是否|应该|可以|怎么|如何|[?？]",action_text))):
            return clarify("你的请求包含否定、询问或多个变更；请明确希望执行哪一个操作，本次未修改。")
        matches = [g for g in goals if g.goal_id in ids or g.goal_id[:8] in ids] if ids else named
        if ids and (len(ids)!=1 or len(matches)!=1 or (named and any(g.goal_id!=matches[0].goal_id for g in named))):
            return clarify("当前作用域无法唯一匹配该目标；请核对名称或短 ID，本次未执行。")
        focus = None
        if not matches and pronoun:
            focus = self.db.execute("SELECT * FROM goal_dialogue_focus WHERE session_id=? AND user_ref=? AND project_id IS ?",
                                    (session,user,project)).fetchone()
            if not focus or datetime.now(timezone.utc)>=datetime.fromisoformat(focus['expires_at']):
                return clarify("此会话没有有效的目标指向；请先提供目标名称或查询目标详情。")
            matches = [g for g in goals if g.goal_id==focus['goal_id']]
            if (pause or resume or terminate or onward or edit or confirm_goal) and matches and (
                    matches[0].revision!=focus['goal_revision'] or control_revision(self.db,user)!=focus['state_revision']):
                return clarify("目标、授权或状态已变化，请先重新查询该目标，再提出操作；本次未执行。")
        if not matches and not pronoun and not ids and query and '目标' in text:
            matches = list(goals)
        if len(matches)!=1:
            return clarify("你指的是哪一个当前作用域目标？请补充名称或短 ID；本次未执行。")
        goal=matches[0];gid=goal.goal_id[:8]
        if edit:
            return "proposal",f"设置目标 {gid} {edit[1]}：{text[edit.end():].strip()}",gid
        if confirm_goal:
            return 'proposal','确认目标 '+gid,gid
        if onward and not (pause or resume or terminate):
            if goal.status=='paused':
                resume=True
            else:
                return ('clarify',f"目标 {goal.title}（{gid}，修订 {goal.revision}）未处于可直接恢复的暂停状态。"
                        "你想查看下一步、调整计划还是人工补证？继续不等于自动执行或新增授权。",gid)
        if '复查' in text and (re.search(r"立即|现在|马上",text) or not re.search(r"结果|状态|情况|记录|上次|最近",text)):
            return clarify("即时复查仍须核对原授权、期限、占用和独立预算；此入口未派发新执行。可先查询已有复查结果或人工接管。")
        if pause or resume or terminate:
            prefix = '暂停目标' if pause else '恢复目标' if resume else '终止目标'
            return 'proposal',f'{prefix} {gid}',gid
        if query:
            return 'read','目标详情 '+gid,gid
        return None


class ControlIntent:
    def __init__(self, db, model):
        self.db, self.model = db, model

    def resolve(self, user_ref, project_id, text):
        if not self.model or len(text) > 200 or _SENSITIVE.search(text):
            return None
        goals = GoalStore(self.db, project_id).list(user_ref)
        task_store = GoalTaskStore(self.db, GoalStore(self.db, project_id))
        tasks = [task for goal in goals for task in
                 (task_store.list_for_goal(user_ref, goal.goal_id[:8]) or ())]
        mentioned = {item.lower() for item in re.findall(
            r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}(?![0-9a-fA-F])", text, re.I)}
        handoffs = (self.db.execute(
            "SELECT h.handoff_id,t.title FROM agent_handoffs h "
            "JOIN personal_goal_tasks t ON t.task_id=h.task_id "
            "WHERE h.user_ref=? AND h.project_id=? ORDER BY h.created_at DESC LIMIT 41",
            (user_ref, project_id)).fetchall() if project_id else ())
        if project_id and len(mentioned) == 1:
            exact = self.db.execute(
                "SELECT h.handoff_id,t.title FROM agent_handoffs h "
                "JOIN personal_goal_tasks t ON t.task_id=h.task_id "
                "WHERE h.user_ref=? AND h.project_id=? AND substr(h.handoff_id,1,8)=?",
                (user_ref, project_id, next(iter(mentioned)))).fetchall()
            if exact:
                handoffs = exact
        artifacts = (self.db.execute(
            "SELECT artifact_id,relative_path FROM agent_artifacts "
            "WHERE user_ref=? AND project_id=? ORDER BY registered_at DESC LIMIT 41",
            (user_ref, project_id)).fetchall() if project_id else ())
        if project_id and len(mentioned) == 1:
            exact = self.db.execute(
                "SELECT artifact_id,relative_path FROM agent_artifacts "
                "WHERE user_ref=? AND project_id=? AND substr(artifact_id,1,8)=?",
                (user_ref, project_id, next(iter(mentioned)))).fetchall()
            if exact:
                artifacts = exact
        too_many = len(goals) + len(tasks) + len(handoffs) + len(artifacts) > 40
        candidates = ([{"id": goal.goal_id[:8], "type": "goal", "title": goal.title}
                       for goal in goals] +
                      [{"id": task.task_id[:8], "type": "task", "title": task.title}
                       for task in tasks] +
                      [{"id": row["handoff_id"][:8], "type": "handoff",
                        "title": row["title"]} for row in handoffs] +
                      [{"id": row["artifact_id"][:8], "type": "artifact",
                        "title": row["relative_path"]} for row in artifacts])
        if too_many:
            narrowed = ([item for item in candidates if item["id"] in mentioned]
                        if mentioned else [item for item in candidates
                                           if len(item["title"]) >= 3 and item["title"] in text])
            candidates = narrowed if 1 <= len(narrowed) <= 2 else []
        if project_id is None:
            candidates = [dict(item, title=item["title"] if item["title"] in text else "")
                          for item in candidates
                          if item["id"] in mentioned or item["title"] in text]
        if _SENSITIVE.search(json.dumps(candidates, ensure_ascii=False)):
            return None
        reason = None
        try:
            data = json.loads(self.model.complete_control_intent(
                {"request": text, "candidates": candidates}))
        except LLMInputError:
            reason = "input_limit"
        except LLMClientError:
            reason = "provider_unavailable"
        except Exception:
            reason = "invalid_output"
        else:
            if (not isinstance(data, dict)
                    or set(data) != {"intent", "reference", "value", "criteria"}
                    or not all(isinstance(data[key], str)
                               for key in ("reference", "value", "criteria"))):
                reason = "invalid_output"
        if project_id:
            self.db.execute(
                "INSERT INTO project_model_routes "
                "(route_id,user_ref,project_id,provider_id,model_id,status,reason_code,at_utc,purpose) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (uuid4().hex, user_ref, project_id,
                 getattr(self.model, "provider_id", "未标明"), self.model.model_id,
                 "failed" if reason else "completed", reason,
                 datetime.now(timezone.utc).isoformat(), "intent"))
        if reason:
            return reason if reason in ("provider_unavailable", "input_limit") else "unavailable"
        intent, ref, value, criteria = (data[key] for key in
                                         ("intent", "reference", "value", "criteria"))
        edits = ("goal_set_title", "goal_set_criteria", "goal_set_deadline", "goal_set_rhythm")
        dependencies = ("task_dependency_add", "task_dependency_remove")
        if intent not in (*edits, "task_create", "handoff_reject", "artifact_register", "artifact_review", "artifact_retract", *dependencies) and (value or criteria):
            return "unavailable"
        if intent in edits and (criteria or not 1 <= len(value.strip()) <=
                (80 if intent == "goal_set_title" else 200) or value not in text
                or "\n" in value):
            return "ambiguous"
        if intent == "task_create" and (not 1 <= len(value.strip()) <= 120
                or not 1 <= len(criteria.strip()) <= 200 or value not in text
                or criteria not in text or "；完成标准" in value
                or "\n" in value + criteria):
            return "ambiguous"
        if intent == "artifact_register" and (project_id is None or criteria or not value.strip()
                or value not in text or "\n" in value):
            return "ambiguous"
        if intent in ("artifact_review", "artifact_retract") and (
                project_id is None or criteria or not 1 <= len(value.strip()) <= 500
                or value not in text or "\n" in value):
            return "ambiguous"
        if intent == "handoff_reject" and (criteria or not 1 <= len(value.strip()) <= 500
                or value not in text or "\n" in value
                or not re.search(r"驳回|拒绝|退回|不接受|不认可", text)):
            return "ambiguous"
        if intent in dependencies and (criteria or not re.fullmatch(r"[0-9a-fA-F]{8}", value)):
            return "ambiguous"
        if (project_id and intent in {"goal_detail", "task_detail", "project_progress"}
                and re.search(r"为什么|为何|解释|原因|怎么理解", text)):
            return "other"
        if intent in ("mutation", "other"):
            return intent if not ref else "unavailable"
        if intent == "personal_select" and not ref:
            return ("proposal", "进入个人模式")
        if intent == "project_model_revoke" and project_id and not ref:
            return ("proposal", "停用项目问答")
        if intent == "goal_create" and not ref:
            return (("proposal", "创建目标：" + text.strip())
                    if 1 <= len(text.strip()) <= 80 else "ambiguous")
        if intent in ("goal_list", "scope_task_list", "project_progress", "mode_status", "project_list", "memory_list",
                      "preference_list", "project_memory_list", "context_basis") and not ref:
            if intent in ("project_memory_list", "context_basis", "project_progress") and project_id is None:
                return "other"
            if intent in ("memory_list", "preference_list") and project_id is not None:
                return "other"
            return {"goal_list": "列出目标", "scope_task_list": "列出当前任务", "project_progress": "项目进展", "mode_status": "当前模式",
                    "project_list": "列出项目", "memory_list": "列出我的记忆",
                    "preference_list": "列出我的偏好",
                    "project_memory_list": "列出项目记忆",
                    "context_basis": "查看当前依据：" + text}[intent]
        previews = ("handoff_preview_codex", "handoff_preview_claude")
        if intent in previews:
            codex_named = bool(re.search(r"Codex", text, re.I))
            claude_named = bool(re.search(r"Claude\s*Code|ClaudeCode", text, re.I))
            if (codex_named and claude_named) or not (
                    codex_named if intent == previews[0] else claude_named):
                return "ambiguous"
        expected = ("task" if intent in ("task_detail", "route_advice", *previews,
                                         "task_start", "task_block", "task_evidence", "task_complete", "task_cancel", *dependencies) else
                    "handoff" if intent in ("handoff_detail", "handoff_receipt", "handoff_reject", "artifact_register") else
                    "artifact" if intent in ("artifact_review", "artifact_retract") else "goal")
        if intent not in ("goal_detail", "task_list", "task_detail",
                           "handoff_detail", "handoff_receipt", "handoff_reject", "artifact_register", "artifact_review", "artifact_retract", "route_advice", *previews, "goal_confirm", "goal_pause",
                           "goal_resume", "goal_terminate", "task_start",
                           "task_block", "task_evidence", "task_complete", "task_cancel",
                           "task_create", *dependencies, *edits):
            return "unavailable"
        matches = [item for item in candidates if item["type"] == expected and item["id"] == ref.lower()]
        if (len(matches) != 1 or (mentioned and (not mentioned <= {ref.lower(), value.lower()}
                if intent in dependencies else mentioned != {ref.lower()}))
                or (intent in ("handoff_detail", "handoff_receipt", "artifact_register")
                    and len(handoffs) > 1 and not mentioned)):
            return "ambiguous"
        if intent in ("artifact_review", "artifact_retract") and len(artifacts) > 1 and not mentioned:
            named = [item for item in artifacts if item["relative_path"] in text]
            if len(named) != 1 or named[0]["artifact_id"][:8] != ref.lower():
                return "ambiguous"
        if intent == "artifact_register":
            return ("proposal", f"登记委派产物 {ref.lower()}：{value.strip()}")
        if intent in ("artifact_review", "artifact_retract"):
            action = "核验" if intent == "artifact_review" else "撤回"
            return ("proposal", f"{action}委派产物 {ref.lower()}：{value.strip()}")
        if intent == "handoff_reject":
            return ("proposal", f"驳回委派回传 {ref.lower()}：{value.strip()}")
        if intent in dependencies:
            other = [item for item in candidates if item["type"] == "task"
                     and item["id"] == value.lower()]
            if (len(other) != 1 or value.lower() == ref.lower()
                    or any(item["id"] not in mentioned and item["title"] not in text
                           for item in (matches[0], other[0]))):
                return "ambiguous"
            return ("proposal", ("添加" if intent == dependencies[0] else "移除") +
                    f"任务依赖 {ref.lower()} {value.lower()}")
        if intent in ("goal_confirm", "goal_pause", "goal_resume", "goal_terminate",
                      "task_start", "task_complete", "task_cancel"):
            prefix = {"goal_confirm": "确认目标 ", "goal_pause": "暂停目标 ", "goal_resume": "恢复目标 ",
                      "goal_terminate": "终止目标 ", "task_start": "开始目标任务 ",
                      "task_complete": "完成目标任务 ",
                      "task_cancel": "取消目标任务 "}[intent]
            return ("proposal", prefix + ref.lower())
        if intent in edits:
            field = {"goal_set_title": "名称", "goal_set_criteria": "完成标准",
                     "goal_set_deadline": "期限", "goal_set_rhythm": "复查节奏"}[intent]
            return ("proposal", f"设置目标 {ref.lower()} {field}：{value.strip()}")
        if intent == "task_create":
            return ("proposal", f"创建目标任务 {ref.lower()}：{value.strip()}；完成标准：{criteria.strip()}")
        if intent == "task_block":
            return ("proposal", f"阻塞目标任务 {ref.lower()}：{text.strip()}")
        if intent == "task_evidence":
            return ("proposal", f"记录任务证据 {ref.lower()} 用户确认：{text.strip()}")
        if intent in previews:
            executor = "Codex" if intent == previews[0] else "ClaudeCode"
            return f"预览任务委派 {ref.lower()} {executor}"
        return {"goal_detail": "目标详情 ", "task_list": "列出目标任务 ",
                "task_detail": "目标任务详情 ", "handoff_detail": "委派详情 ",
                "handoff_receipt": "核验委派回执 ",
                "route_advice": "任务执行建议 "}[intent] + ref.lower()
