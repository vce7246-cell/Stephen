"""Explicit Goal commands on an authenticated conversation turn."""

import re
import json
from uuid import uuid4

from runtime.goals.store import Goal, GoalStore
from runtime.core.goal_deadlines import deadline_state
from runtime.goals.tasks import GoalTask, GoalTaskStore
from runtime.goals.reviews import GoalReviewStore
from runtime.goals.progress import GoalProgressStore
from runtime.goals.personal_task_links import GoalPersonalTaskLinks
from runtime.database.repositories import Repository
from datetime import datetime, timedelta, timezone
from runtime.harness.service import TaskResult


_CREATE = re.compile(r"^创建目标[：:]\s*(.+)$")
_BUDGET = re.compile(r"^目标预算 ([0-9a-fA-F]{8})$")
_BUDGET_SET = re.compile(r"^设置目标预算 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_DETAIL = re.compile(r"^目标详情\s*([0-9a-fA-F]{8})$")
_EVIDENCE_DETAIL = re.compile(r"^目标证据详情\s*([0-9a-fA-F]{8})$")
_FIELD = re.compile(r"^设置目标\s+([0-9a-fA-F]{8})\s+(名称|完成标准|期限|复查节奏|完成计划)[：:]\s*(.+)$")
_TASK_NECESSITY = re.compile(r"^设置任务必要性 ([0-9a-fA-F]{8})[：:]\s*(必要|参考)$")
_LINK_NECESSITY = re.compile(r"^设置关联任务必要性 ([0-9a-fA-F]{8}) ([0-9a-fA-F-]{36})[：:]\s*(必要|参考)$")
_MILESTONE_TASK = re.compile(r"^关联里程碑任务 ([0-9a-fA-F]{8}) ([0-9a-fA-F]{8})$")
_DIRECT_EVIDENCE = re.compile(r"^确认目标直接证据 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_NECESSITY = {"required": "必要", "reference": "参考", "unclassified": "待分类"}
_ACTION = re.compile(r"^(确认目标|暂停目标|恢复目标|终止目标|确认终止目标)\s+([0-9a-fA-F]{8})$")
_LIST = frozenset({"列出目标", "我的目标"})
_LIST_PAGE = re.compile(r"^(?:列出目标|我的目标) 页 ([1-9][0-9]{0,3})$")
_TASK_CREATE = re.compile(r"^创建目标任务 ([0-9a-fA-F]{8})[：:]\s*(.+?)[；;]完成标准[：:]\s*(.+)$")
_TASK_LIST = re.compile(r"^列出目标任务 ([0-9a-fA-F]{8})$")
_SCOPE_TASK_LIST = re.compile(r"^列出当前任务(?: 页 ([1-9][0-9]{0,3}))?$")
_TASK_DETAIL = re.compile(r"^目标任务详情\s*([0-9a-fA-F]{8})$")
_TASK_DEPENDENCY = re.compile(r"^(添加|移除)任务依赖 ([0-9a-fA-F]{8}) ([0-9a-fA-F]{8})$")
_TASK_DISPUTE_REPORT = re.compile(r"^提出任务证据争议 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_TASK_DISPUTE_RESOLVE = re.compile(r"^确认任务争议已处理 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_TASK_EVIDENCE_INVALIDATE = re.compile(r"^标记任务证据失效 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_TASK_EVIDENCE = re.compile(r"^记录任务证据 ([0-9a-fA-F]{8}) 用户确认[：:]\s*(.+)$")
_TASK_BLOCK = re.compile(r"^阻塞目标任务 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_TASK_ACTION = re.compile(r"^(开始目标任务|完成目标任务|取消目标任务) ([0-9a-fA-F]{8})$")
_REVIEW = re.compile(r"^复查目标 ([0-9a-fA-F]{8})[：:]状态[：:]?(进展正常|有风险|受阻|已达成)[；;]总结[：:]([^；;]+)[；;]下一步[：:]([^；;]+)$")
_REVIEW_STATUS = {"进展正常": "on_track", "有风险": "at_risk", "受阻": "blocked", "已达成": "achieved"}
_REVIEW_SCHEDULE = re.compile(r"^申请启用目标复查 ([0-9a-fA-F]{8}) (每天|每周一|每周二|每周三|每周四|每周五|每周六|每周日) ([0-2][0-9]:[0-5][0-9]) ([A-Za-z_+-]+(?:/[A-Za-z0-9_+-]+)+)$")
_MILESTONE_CREATE = re.compile(r"^创建里程碑 ([0-9a-fA-F]{8})[：:]\s*(.+?)[；;]预期证据[：:]\s*(.+)$")
_MILESTONE_EVIDENCE = re.compile(r"^确认里程碑 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_MILESTONE_LIST = re.compile(r"^列出里程碑 ([0-9a-fA-F]{8})$")
_EVIDENCE_INVALIDATE = re.compile(r"^标记目标证据失效 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_DISPUTE_REPORT = re.compile(r"^提出目标证据争议 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_DISPUTE_RESOLVE = re.compile(r"^确认目标争议已处理 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_EVIDENCE_RECHECK = re.compile(r"^复核目标证据 ([0-9a-fA-F]{8})$")
_EVIDENCE_ACK = re.compile(r"^确认待核验证据 ([0-9a-fA-F]{8})[：:]\s*(.+)$")
_TASK_LINK = re.compile(r"^关联个人任务 ([0-9a-fA-F]{8}) ([0-9a-fA-F-]{36}) (专属|参考)$")
_COMPLETION = re.compile(r"^(申请完成目标|确认完成目标) ([0-9a-fA-F]{8})$")
_REVIEW_WEEKDAY = {"每周一": 0, "每周二": 1, "每周三": 2, "每周四": 3, "每周五": 4, "每周六": 5, "每周日": 6}
_FIELD_NAME = {"名称": "title", "完成标准": "success_criteria", "期限": "deadline_note",
               "复查节奏": "review_rhythm", "完成计划": "completion_mode"}
_HELP = ("预算：目标预算 ID；设置目标预算 ID：JSON（首次需明确完整限制；periodic_recap 为周期回顾开关）。"
         "目标指令：创建目标：名称；列出目标；目标详情 ID；"
         "设置目标 ID 名称：内容 / 完成标准：内容 / 期限：带时区ISO时间或无期限 / 复查节奏：内容 / 完成计划：里程碑或无里程碑；"
         "设置任务必要性 TaskID：必要或参考；设置关联任务必要性 GoalID 完整个人TaskID：必要或参考；"
         "关联里程碑任务 里程碑ID TaskID；确认目标直接证据 GoalID：已满足全部完成标准的用户证据；"
         "确认里程碑/目标直接证据可追加：；引用任务证据：证据短ID=所支撑标准；引用目标证据：证据短ID=所支撑标准|证据短ID=其他标准；目标证据详情 证据短ID；"
         "确认目标 ID；列出目标 页 <页码>；列出当前任务；项目进展；创建里程碑 ID：名称；预期证据：描述；列出里程碑 ID；确认里程碑 里程碑ID：用户证据；申请完成目标 ID；确认完成目标 ID；确认待核验证据 证据ID：处理说明；标记目标证据失效 证据ID：原因；复核目标证据 证据ID；提出目标证据争议 证据ID：原因；确认目标争议已处理 争议ID：人工核对说明；关联个人任务 目标ID 完整TaskID 专属/参考；申请启用目标复查 ID 每天/每周一至周日 HH:MM 时区；预览目标复查授权 ID；确认目标复查授权 审批ID；停用目标复查 ID；暂停目标 ID；恢复目标 ID；终止目标 ID；复查目标 ID：状态：进展正常/有风险/受阻/已达成；总结：内容；下一步：内容。已确认目标的任务：创建目标任务 目标ID：名称；完成标准：结果；列出目标任务 目标ID；目标任务详情 任务ID；添加任务依赖 任务ID 前置任务ID；移除任务依赖 任务ID 前置任务ID；开始目标任务 任务ID；记录任务证据 任务ID 用户确认：说明；标记任务证据失效 证据ID：原因；提出任务证据争议 证据ID：原因；确认任务争议已处理 争议ID：人工核对说明；完成目标任务 任务ID；阻塞目标任务 任务ID：原因；取消目标任务 任务ID。")


class GoalGateway:
    def __init__(self, agent, store: GoalStore, task_store: GoalTaskStore | None = None,
                 review_store: GoalReviewStore | None = None,
                 progress_store: GoalProgressStore | None = None,
                 personal_task_links: GoalPersonalTaskLinks | None = None, research=None):
        self.agent, self.store = agent, store
        self.task_store = task_store or GoalTaskStore(store.db, store)
        self.review_store = review_store or GoalReviewStore(store.db, store)
        self.progress_store = progress_store or GoalProgressStore(store.db, store)
        self.personal_task_links = personal_task_links or GoalPersonalTaskLinks(store.db, store)
        self.research = research
        self.harness = agent.harness

    def create_session(self, user_ref: str) -> str:
        return self.agent.create_session(user_ref)

    @staticmethod
    def _is_goal_request(text: str) -> bool:
        return bool(re.match(
            r"^(?:项目进展|创建目标|列出目标|列出当前任务|我的目标|目标预算|目标详情|目标证据详情|设置目标|确认目标|"
            r"暂停目标|恢复目标|终止目标|确认终止目标|设置任务必要性|设置关联任务必要性|关联里程碑任务|确认目标直接证据|复查目标|申请启用目标复查|预览目标复查授权|确认目标复查授权|停用目标复查|创建里程碑|列出里程碑|确认里程碑|申请完成目标|确认完成目标|确认待核验证据|标记目标证据失效|复核目标证据|提出目标证据争议|确认目标争议已处理|关联个人任务|删除.*目标|创建目标任务|列出目标任务|目标任务详情|"
            r"确认这个目标|确认那个目标|目标怎么样了|那个目标怎么样了|"
            r"添加任务依赖|移除任务依赖|开始目标任务|完成目标任务|取消目标任务|阻塞目标任务|记录任务证据|标记任务证据失效|提出任务证据争议|确认任务争议已处理)", text))

    @staticmethod
    def _status(goal: Goal) -> str:
        return {"draft": "草稿", "confirmed": "已确认", "paused": "已暂停",
                "terminated": "已终止", "completed": "已完成"}[goal.status]

    def _format(self, goal: Goal) -> str:
        status = {"draft": "草稿", "confirmed": "已确认（尚未启用后台推进）",
                  "paused": "已暂停", "terminated": "已终止", "completed": "已完成"}[goal.status]
        if goal.status == "paused" and not goal.confirmed_at:
            status += "，修改后待重新确认"
        disputes = self.progress_store.disputes_for_goal(goal.user_ref, goal.goal_id[:8]) or ()
        if any(item["status"] == "open" for item in disputes):
            status += "（证据争议待处理）"
        task_disputes = tuple(self.store.db.execute(
            "SELECT d.* FROM task_evidence_disputes d WHERE d.goal_id=? AND d.user_ref=? "
            "ORDER BY d.reported_at,d.dispute_id", (goal.goal_id, goal.user_ref)))
        if any(item["status"] == "open" for item in task_disputes):
            status += "（任务证据争议待处理）"
        task_lines = []
        tasks = self.task_store.list_for_goal(goal.user_ref, goal.goal_id[:8]) or ()
        for task in tasks:
            evidence = self.task_store.evidence(goal.user_ref, task.task_id[:8]) or ()
            task_lines.append(
                f"- {task.task_id[:8]}｜{task.title}｜{self._task_status(task)}｜{_NECESSITY[task.necessity]}｜更新：{task.updated_at}｜证据 {sum(item.valid for item in evidence)} 条有效，{len(evidence)} 条历史")
        task_summary = ("\n关联任务：\n" + "\n".join(task_lines)
                        if task_lines else "\n关联任务：暂无")
        personal_links = self.personal_task_links.list_for_goal(goal.user_ref, goal.goal_id[:8]) or ()
        link_summary = ("\n个人提醒 Task：\n" + "\n".join(
            f"- {item['task_id']}｜{item['title']}｜{'目标专属' if item['relation'] == 'dedicated' else '独立参考'}｜{item['status']}｜必要性：{_NECESSITY[item['necessity']]}"
            for item in personal_links) if personal_links else "\n个人提醒 Task：暂无")
        milestones = self.progress_store.list_for_goal(goal.user_ref, goal.goal_id[:8]) or ()
        evidence = self.progress_store.evidence_for_goal(goal.user_ref, goal.goal_id[:8]) or ()
        milestone_summary = ("\n里程碑：\n" + "\n".join(
            f"- {item.milestone_id[:8]}｜{item.title}｜{item.status}｜预期：{item.expected_evidence}"
            for item in milestones) if milestones else "\n里程碑：暂无")
        supports = self.store.db.execute(
            "SELECT l.milestone_id,t.task_id,t.necessity FROM goal_task_milestones l "
            "JOIN personal_goal_tasks t ON t.task_id=l.task_id WHERE t.goal_id=? AND t.user_ref=? "
            "ORDER BY l.milestone_id,t.task_id", (goal.goal_id, goal.user_ref)).fetchall()
        for item in supports:
            milestone_summary += (f"\n支撑关系：{item['task_id'][:8]}（{_NECESSITY[item['necessity']]}）"
                                  f" → 里程碑 {item['milestone_id'][:8]}")
        states = {row["evidence_id"]: (self.progress_store.evidence_identity(goal.user_ref, row["evidence_id"][:8])
                  or {}).get("availability", "indeterminate") for row in evidence}
        evidence_summary = f"\nGoal 证据：{sum(s == 'available' for s in states.values())} 条当前可用，{len(evidence)} 条历史记录；引用复用不计独立成果。"
        for row in evidence[-5:]:
            label = {"tool_verified": "工具来源", "user_confirmation": "用户确认",
                     "pending_verification": "待核验"}[row["evidence_type"]]
            state_label = {"available": "有效", "invalid": "已失效", "indeterminate": "待核验（暂不可核验）",
                           "authorization_required": "来源授权缺失"}[states[row["evidence_id"]]]
            evidence_summary += (f"\n- {row['evidence_id'][:8]}｜{label}｜{state_label}｜"
                                 f"{row['summary']}" +
                                 (f"｜来源：{row['source_ref'][:120]}" if row["source_ref"] else ""))
            if row["source_ref"] and row["evidence_type"] == "user_confirmation":
                try:
                    refs = [ref for items in json.loads(row["source_ref"]).values() for ref in items]
                    evidence_summary += f"\n  支撑引用 {len(refs)} 项；不计为独立成果："
                    evidence_summary += "；".join(f"{r['evidence_id'][:8]} → {r['criterion']}" for r in refs)
                except (ValueError, TypeError, KeyError):
                    evidence_summary += "\n  引用关系不可核验。"
        for row in evidence[-5:]:
            checked = self.progress_store.latest_source_recheck(goal.user_ref, row["evidence_id"])
            if checked:
                label = {"available": "本次可访问", "invalid": "已失效或撤回", "indeterminate": "暂不可判断",
                         "authorization_required": "来源授权缺失"}[checked["status"]]
                evidence_summary += f"\n  来源复核 {row['evidence_id'][:8]}｜{label}｜{checked['checked_at']}"
        dispute_summary = ("\n证据争议：\n" + "\n".join(
            f"- {item['dispute_id'][:8]}｜证据 {item['evidence_id'][:8]}｜"
            f"{'待处理' if item['status'] == 'open' else '用户确认已处理'}｜原因：{item['reason']}"
            for item in disputes[-5:])) if disputes else ""
        task_dispute_summary = ("\nTask 证据争议：\n" + "\n".join(
            f"- {item['dispute_id'][:8]}｜Task {item['task_id'][:8]}｜证据 {item['evidence_id'][:8]}｜"
            f"{'待处理' if item['status'] == 'open' else '用户确认已处理'}｜原因：{item['reason']}"
            for item in task_disputes[-5:])) if task_disputes else ""
        reviews = self.review_store.list_for_goal(goal.user_ref, goal.goal_id[:8]) or ()
        latest_review = reviews[-1] if reviews else None
        project_goal = goal.project_id is not None
        schedule = None if project_goal else self.review_store.schedule_request(goal.user_ref, goal.goal_id[:8])
        authorization = None if project_goal else self.review_store.authorization(goal.user_ref, goal.goal_id[:8])
        repository = Repository(self.store.db)
        now = datetime.now(timezone.utc)
        authorized = bool(authorization and authorization["status"] == "active" and
                          repository.valid_goal_review(
                              authorization["schedule_id"], authorization["grant_id"],
                              goal.goal_id, now))
        from runtime.ai_research.grants import active_source_grants
        research_ready = not project_goal and bool(active_source_grants(
            self.store.db, goal.user_ref, now))
        if goal.status == "confirmed" and authorized:
            status = ("已确认（自动复查已授权，来源授权在执行时复核）" if research_ready
                      else "受阻（缺少有效 AI Research 来源授权）")
        if schedule and schedule["status"] == "requested":
            rhythm = (f"每天 {schedule['local_time']}" if schedule["cadence"] == "daily"
                      else f"每周{('一','二','三','四','五','六','日')[schedule['weekday']]} {schedule['local_time']}")
            label = ("已授权，待执行时核对来源" if research_ready else "受阻，缺少来源授权") if authorized else "受阻，需重新授权" if authorization and authorization["status"] == "active" else "已记录，待单独授权"
            next_at = (repository.one("schedules", "schedule_id", authorization["schedule_id"])["next_run_at"]
                       if authorized else None)
            schedule_summary = f"\n复查计划：{label}（{rhythm}，{schedule['timezone']}）。"
            if next_at:
                schedule_summary += f"下次计划复查：{next_at}。"
        else:
            schedule_summary = ("\n项目自动复查：未启用。" if project_goal else "\n复查计划请求：暂无。")
        review_summary = (f"\n最近人工复查：{latest_review.assessment}｜{latest_review.summary}｜下一步：{latest_review.next_step}"
                          if latest_review else "\n复查记录：暂无")
        automated = (None if project_goal else
                     self.review_store.latest_automated_review(goal.user_ref, goal.goal_id[:8]))
        automated_summary = (f"\n最近自动复查：{automated}" if automated else "\n自动复查：暂无核验结果")
        notification_summary = ("\n项目自动复查通知：不适用" if project_goal else
                                f"\n最近自动复查通知：{self.review_store.latest_notification_reason(goal.user_ref, goal.goal_id[:8])}")
        lifecycle = self.store.lifecycle(goal.user_ref, goal.goal_id[:8])
        lifecycle_label = {"pending_confirmation": "待确认", "active": "进行中",
                           "blocked": "受阻／待授权", "paused": "已暂停",
                           "completed": "已完成", "terminated": "已终止",
                           "needs_verification": "待核验"}.get(lifecycle, "待核验")
        scope_label = "个人" if not project_goal else f"项目 {goal.project_id[:8]}"
        if goal.status == "draft":
            boundary = "目标未确认；工具、委派、自动复查及通知均未获此草稿授权。"
        elif project_goal:
            boundary = "项目自动复查与通知未启用；工具和委派需单独授权。"
        else:
            boundary = "后台复查、研究来源与通知以各自独立授权及有效期为准。"
        deadline_label = {
            "expired": "已逾期，自主推进受阻，可查询与人工接管",
            "future": "未到期", "unlimited": "明确无期限",
            "unset": "未设置，须确认期限或无期限",
            "unconfirmed": "历史或模糊期限待确认；请给出如2026-12-01T09:00:00+08:00或无期限",
        }[deadline_state(goal.deadline_note, now)]
        feedback = self.store.db.execute(
            "SELECT state,next_step FROM goal_review_feedback WHERE goal_id=? AND user_ref=? AND goal_revision=? "
            "ORDER BY rowid DESC LIMIT 1", (goal.goal_id, goal.user_ref, goal.revision)).fetchone()
        from runtime.goals.execution import GoalExecutionControl
        control_summary = GoalExecutionControl(self.store.db).describe(goal.user_ref, goal.goal_id, now)
        control_history = GoalExecutionControl(self.store.db).history(goal.user_ref, goal.goal_id)
        if control_history and control_history["feedback"]:
            rows = control_history["feedback"]
            control_summary += (f"\n自动反馈历史共 {len(rows)} 项（最近3项，合并／限频不删除历史）：" +
                                "；".join(f"{row['run_id']} {row['state']}/{row['notice_decision']}"
                                          for row in rows[-3:]))
        return (f"{goal.title}（ID：{goal.goal_id[:8]}，状态：{status}；流程：{lifecycle_label}）\n"
                f"作用域：{scope_label}\n授权与通知边界：{boundary}\n"
                f"完成标准：{goal.success_criteria or '待设置'}\n"
                f"完成计划：{'无里程碑（直接标准验收）' if goal.completion_mode == 'direct' else '里程碑验收'}\n"
                f"期限：{goal.deadline_note or '待设置'}\n"
                f"期限状态：{deadline_label}\n"
                f"更新：{goal.updated_at}\n"
                f"复查节奏：{goal.review_rhythm or '待设置'}\n{control_summary}\n"
                "下一步：" + ("目标已完成；若需继续，请创建新目标。" if goal.status == "completed" else
                              "目标已终止。" if goal.status == "terminated" else
                              "已暂停；按原确认流程核对期限、计划与授权后再恢复。" if goal.status == "paused" else
                              "设置缺失信息并确认目标。" if not all((goal.success_criteria, goal.deadline_note, goal.review_rhythm)) else
                              "确认本次目标修改。" if not goal.confirmed_at else
                              feedback["next_step"] if feedback and feedback["state"] in {"blocked", "unknown", "needs_confirmation"} else
                              "项目自动复查未启用；请在本项目人工复查并核对 Task 与证据。" if project_goal else
                              "按约定手动复查并核对 Task 与证据。" if "手动" in (goal.review_rhythm or "") else
                              ("自动复查按已授权周期进行，执行和通知前重查 Goal 与 Grant。"
                               if authorized and research_ready else
                               "复查受阻；请检查 Goal Review 与 AI Research 的独立授权。")) + milestone_summary + evidence_summary + dispute_summary + task_dispute_summary + link_summary + task_summary + review_summary + automated_summary + notification_summary + schedule_summary)

    def interactive(self, session_id: str, user_ref: str, text: str) -> TaskResult:
        clean = text.strip().rstrip("。.!！ ")
        if not self._is_goal_request(clean):
            return self.agent.interactive(session_id, user_ref, text)
        self.harness.turns(session_id, user_ref)
        try:
            state, reply = self._handle(user_ref, clean)
        except ValueError:
            state, reply = "waiting_input", "目标 ID 有歧义，暂不能操作，请先核对目标列表。"
        return TaskResult(str(uuid4()), state, reply)

    def _task_status(self, task: GoalTask) -> str:
        state = self.task_store.progress_status(task.user_ref, task.task_id[:8])
        return {"planned": "待办", "in_progress": "进行中", "blocked": "受阻",
                "needs_verification": "待核验", "completed": "已完成",
                "cancelled": "已取消"}[state]

    def _handle_task(self, user_ref: str, text: str) -> tuple[str, str] | None:
        match = _TASK_CREATE.fullmatch(text)
        if match:
            title, criteria = match[2].strip(), match[3].strip()
            if not 1 <= len(title) <= 120 or not 1 <= len(criteria) <= 200:
                return "waiting_input", "任务名称须为 1–120 字，完成标准须为 1–200 字。"
            task = self.task_store.create(user_ref, match[1].lower(), title, criteria)
            return (("completed", f"已创建 Goal Task {task.task_id[:8]}：{task.title}。默认必要，未完成将阻断Goal完成；参考任务须明确调整并重确认计划。")
                    if task else ("waiting_input", "仅归属于已确认且未暂停的目标时可创建任务。"))
        match = _TASK_LIST.fullmatch(text)
        if match:
            tasks = self.task_store.list_for_goal(user_ref, match[1].lower())
            if tasks is None:
                return "waiting_input", "未找到该目标。"
            if not tasks:
                return "completed", "该目标目前没有任务。"
            return "completed", "目标任务：\n" + "\n".join(
                f"{task.task_id[:8]}｜{task.title}｜{self._task_status(task)}｜{_NECESSITY[task.necessity]}｜更新：{task.updated_at}" for task in tasks)
        match = _TASK_DEPENDENCY.fullmatch(text)
        if match:
            change = (self.task_store.add_dependency if match[1] == "添加" else
                      self.task_store.remove_dependency)
            applied = change(user_ref, match[2].lower(), match[3].lower())
            return (("completed", "任务依赖已更新；前置任务未完成时不会开始后续任务。")
                    if applied else ("waiting_input", "依赖未更新：须为同一已确认目标下的任务，后续任务尚未开始；不能重复、循环或依赖已取消任务。"))

        match = _TASK_DETAIL.fullmatch(text)
        if match:
            task = self.task_store.get(user_ref, match[1].lower())
            if not task:
                return "waiting_input", "未找到该任务。"
            evidence = self.task_store.evidence(user_ref, match[1].lower()) or ()
            lines = [f"{task.title}（ID：{task.task_id[:8]}，状态：{self._task_status(task)}）",
                     f"完成标准：{task.success_criteria}",
                     f"必要性：{_NECESSITY[task.necessity]}", f"更新：{task.updated_at}"]
            handoff = self.store.db.execute(
                "SELECT h.handoff_id,h.executor,h.status,h.created_at,x.status AS execution_status "
                "FROM agent_handoffs h LEFT JOIN codex_executions x "
                "ON x.handoff_id=h.handoff_id AND x.user_ref=h.user_ref "
                "WHERE h.task_id=? AND h.user_ref=? "
                "ORDER BY h.rowid DESC LIMIT 1", (task.task_id, user_ref)).fetchone()
            if handoff and handoff["status"] == "pending":
                executor = {"codex": "Codex", "claude_code": "Claude Code"}[handoff["executor"]]
                expired = (datetime.now(timezone.utc) - datetime.fromisoformat(
                    handoff["created_at"]) > timedelta(minutes=10))
                lines.append(f"执行主体：用户（{executor} 交接预览"
                             + ("已过期；请重新预览，未委派或执行）" if expired else
                                "待确认；未委派或执行）"))
            elif handoff and handoff["status"] in {"ready", "needs_verification"}:
                executor = {"codex": "Codex", "claude_code": "Claude Code"}[handoff["executor"]]
                lines.append(f"执行主体：{executor}（交接 {handoff['status']}；结果需单独核验）")
            else:
                lines.append("执行主体：用户（无进行中的专用 Agent 交接）")
            if handoff:
                short_handoff = handoff["handoff_id"][:8]
                lines.append(f"最近交接：{short_handoff}（{handoff['status']}）｜查看：委派详情 {short_handoff}")
                if handoff["execution_status"] == "unknown":
                    lines.append("待核对：Codex 执行结果未知；先核对隔离工作树和可能的外部效果，不自动重试。")
                elif handoff["execution_status"] == "returned" and self.store.project_id is not None:
                    from runtime.router.codex_cli import git_change_status
                    change = git_change_status(self.store.db, user_ref, self.store.project_id,
                                               handoff["handoff_id"])
                    if change:
                        lines.append("Git 来源核对：" + change)
            if self.store.project_id is not None:
                from runtime.router.artifacts import AgentArtifactStore
                artifact_store = AgentArtifactStore(self.store.db)
                artifacts = artifact_store.for_task(
                    user_ref, self.store.project_id, task.task_id[:8])
                lines.extend(
                    f"委派产物 {row['artifact_id'][:8]}｜交接 {row['handoff_id'][:8]}｜"
                    f"文件 {row['relative_path']}｜SHA-256：{row['sha256']}｜"
                    f"回执完整性：{receipt}｜文件：{file_state}｜"
                    f"状态：{state}｜人工代码/测试核验："
                    f"{artifact_store.review_label(row, state)}"
                    for row, state in artifacts
                    for receipt, file_state in [artifact_store.states(row)])
                if handoff and handoff["execution_status"] == "returned" and not artifacts:
                    lines.append("委派产物：尚无登记的可访问交付。")
                    lines.append("下一步：核对 Git 改动与可访问文件；如有交付，登记产物后独立核验代码和测试。")
                if artifacts:
                    lines.append("下一步：产物与回执有效且人工核验后，再独立确认 Task 业务证据。")
                from runtime.router.service import AgentRouter
                note = AgentRouter(self.store.db).unknown_execution_note(
                    user_ref, self.store.project_id, task.task_id)
                if note and not (handoff and handoff["execution_status"] == "unknown"):
                    lines.append("待核对：" + note.strip())
            if task.status == "completed" and self.task_store.progress_status(
                    user_ref, task.task_id[:8]) == "needs_verification":
                if self.store.is_completed(task.goal_id):
                    lines.append("下一步：Goal 已完成，保留历史；请人工核对证据争议，不能重开该 Task。")
                elif handoff and handoff["status"] == "needs_verification":
                    lines.append("下一步：先核验或驳回待核验交接；旧执行不会自动重试。")
                else:
                    lines.append(f"下一步：核对失效原因；如需重做，发送 开始目标任务 {task.task_id[:8]}，"
                                 "再记录并核验新证据。旧批准不会重放。")
            dependencies = self.task_store.dependencies(user_ref, match[1].lower()) or ()
            lines.append("前置任务：" + ("；".join(
                f"{item.title}（{item.task_id[:8]}，{self._task_status(item)}）"
                for item in dependencies) if dependencies else "无"))
            if task.block_reason:
                lines.append(f"阻碍：{task.block_reason}")
            lines.extend(f"证据（用户确认，{'有效' if item.valid else '已失效'}，ID：{item.evidence_id[:8]}）：{item.summary}"
                         + (f"｜失效原因：{item.invalid_reason}" if not item.valid else "")
                         for item in evidence)
            disputes = self.task_store.disputes_for_task(user_ref, match[1].lower()) or ()
            lines.extend(f"证据争议 {item['dispute_id'][:8]}｜证据 {item['evidence_id'][:8]}｜"
                         f"{'待处理' if item['status'] == 'open' else '用户确认已处理'}｜原因：{item['reason']}"
                         for item in disputes[-5:])
            return "completed", "\n".join(lines)
        match = _TASK_EVIDENCE.fullmatch(text)
        if match:
            summary = match[2].strip()
            if not 1 <= len(summary) <= 500:
                return "waiting_input", "证据摘要须为 1–500 字。"
            evidence = self.task_store.add_user_evidence(user_ref, match[1].lower(), summary)
            return (("completed", f"已记录用户确认（证据 ID：{evidence.evidence_id[:8]}）。" +
                     "这是用户陈述，不代表系统已独立核验。") if evidence else
                    ("waiting_input", "证据未保存：请仅提交不含凭据/敏感信息的用户确认，且任务须进行中、受阻或已完成但证据待核验。"))
        match = _TASK_DISPUTE_REPORT.fullmatch(text)
        if match:
            dispute_id = self.task_store.report_completed_dispute(
                user_ref, match[1].lower(), match[2])
            return (("completed", f"已登记已完成 Goal 中 Task 的证据争议 {dispute_id[:8]}；完成历史保留，争议待处理。")
                    if dispute_id else ("waiting_input", "仅本人已完成 Goal 的已完成 Task 有效证据可提出争议；重复争议或敏感原因不接受。"))
        match = _TASK_DISPUTE_RESOLVE.fullmatch(text)
        if match:
            resolved = self.task_store.resolve_completed_dispute(
                user_ref, match[1].lower(), match[2])
            return (("completed", "已记录用户人工核对并处理 Task 证据争议；完成历史保留，不代表工具重新核验。")
                    if resolved else ("waiting_input", "争议不在当前目标作用域、已处理或说明无效。"))
        match = _TASK_EVIDENCE_INVALIDATE.fullmatch(text)
        if match:
            changed = self.task_store.invalidate_evidence(user_ref, match[1].lower(), match[2])
            return (("completed", "任务证据已标记失效；若已完成任务缺少有效依据，状态显示待核验，后续依赖暂不能推进。")
                    if changed else ("waiting_input", "证据不属于当前目标作用域、已失效、Goal 已完成或原因无效。"))
        match = _TASK_BLOCK.fullmatch(text)
        if match:
            reason = match[2].strip()
            task = self.task_store.block(user_ref, match[1].lower(), reason) if reason else None
            return (("completed", f"任务已标为受阻：{reason}") if task else
                    ("waiting_input", "仅已确认目标下的待办或进行中任务可标记受阻，并需提供原因。"))
        match = _TASK_ACTION.fullmatch(text)
        if match:
            action, task_id = match[1], match[2].lower()
            if action == "开始目标任务":
                task = self.task_store.start(user_ref, task_id)
                return (("completed", "任务已开始。") if task else
                        ("waiting_input", "仅已确认目标下的待办、受阻或已完成但待核验任务可开始，且前置任务须全部完成。"))
            if action == "取消目标任务":
                task = self.task_store.cancel(user_ref, task_id)
                return (("completed", "任务已取消。") if task else
                        ("waiting_input", "该任务当前状态不可取消。"))
            task, error = self.task_store.complete(user_ref, task_id)
            return (("completed", "任务已完成；证据仍按其来源标记。") if task else
                    ("waiting_input", error))
        return None
    def _handle(self, user_ref: str, text: str) -> tuple[str, str]:
        budget = _BUDGET.fullmatch(text) or _BUDGET_SET.fullmatch(text)
        if budget:
            from runtime.goals.execution import GoalExecutionControl
            if self.store.project_id is not None:
                return "waiting_input", "当前预算控制仅支持个人 Goal，不跨项目访问。"
            control = GoalExecutionControl(self.store.db)
            now = datetime.now(timezone.utc)
            if _BUDGET.fullmatch(text):
                description = control.describe(user_ref, budget[1].lower(), now)
                return ("completed", description) if description else ("waiting_input", "未找到本人已配置复查的目标。")
            try:
                updated = control.configure_policy(user_ref, budget[1].lower(), json.loads(budget[2]), now)
            except (ValueError, TypeError) as exc:
                return "waiting_input", "预算未更新：" + str(exc)
            return (("completed", "已确认预算配置；不扩展来源、模型、通知或期限授权，不清除历史用量。\n" +
                     json.dumps(updated, ensure_ascii=False)) if updated else
                    ("waiting_input", "预算未更新：须为本人未逾期、未暂停且有有效复查授权的个人目标。"))
        match = _EVIDENCE_DETAIL.fullmatch(text)
        if match:
            identity = self.progress_store.evidence_identity(user_ref, match[1].lower())
            return (("completed", "目标证据身份与当前来源状态（不代表独立成果）：\n" +
                     json.dumps(identity, ensure_ascii=False, indent=2)) if identity else
                    ("waiting_input", "证据不属于本人当前作用域或短ID不明确。"))
        match = _TASK_NECESSITY.fullmatch(text)
        if match:
            saved = self.task_store.set_necessity(
                user_ref, match[1].lower(), "required" if match[2] == "必要" else "reference")
            return (("completed", "任务必要性已保存；请核对全部完成标准的覆盖并重新确认目标，原完成证据须重新核对。")
                    if saved else ("waiting_input", "未找到当前作用域内可调整的任务。"))
        match = _LINK_NECESSITY.fullmatch(text)
        if match:
            saved = self.personal_task_links.set_necessity(
                user_ref, match[1].lower(), match[2].lower(),
                "required" if match[3] == "必要" else "reference")
            return (("completed", "关联任务必要性已保存；专属/独立管理关系不变，请核对标准覆盖并重新确认目标。")
                    if saved else ("waiting_input", "未找到本人当前作用域内的任务关联。"))
        match = _MILESTONE_TASK.fullmatch(text)
        if match:
            saved = self.progress_store.link_task(user_ref, match[1].lower(), match[2].lower())
            return (("completed", "里程碑支撑任务已关联；请核对标准覆盖并重新确认目标。必要任务即使未关联里程碑也阻断Goal完成。")
                    if saved else ("waiting_input", "须为同用户、同作用域、同一未完成目标的任务和里程碑。"))
        match = _DIRECT_EVIDENCE.fullmatch(text)
        if match:
            try:
                saved = self.progress_store.confirm_direct_evidence(user_ref, match[1].lower(), match[2])
            except ValueError as exc:
                return "waiting_input", str(exc)
            return (("completed", "已记录对当前全部完成标准的用户直接确认证据，不代表工具独立核验；仍须申请并确认Goal完成。")
                    if saved else ("waiting_input", "须先显式设置无里程碑计划并确认目标；暂停、终态或存在里程碑时不可记录。"))
        match = _EVIDENCE_INVALIDATE.fullmatch(text)
        if match:
            changed = self.progress_store.invalidate_evidence(user_ref, match[1].lower(),
                                                             match[2].strip())
            return (("completed", "证据已标记失效；关联里程碑及待确认的完成请求已重新待核验。")
                    if changed else ("waiting_input", "证据不属于当前目标作用域、已失效、目标已完成或原因无效。"))
        match = _DISPUTE_REPORT.fullmatch(text)
        if match:
            dispute_id = self.progress_store.report_completed_dispute(
                user_ref, match[1].lower(), match[2])
            return (("completed", f"已登记已完成 Goal 的证据争议 {dispute_id[:8]}；完成历史保留，争议待处理。")
                    if dispute_id else ("waiting_input", "仅本人已完成目标中的有效证据可提出争议；重复争议或敏感原因不接受。"))
        match = _DISPUTE_RESOLVE.fullmatch(text)
        if match:
            resolved = self.progress_store.resolve_completed_dispute(
                user_ref, match[1].lower(), match[2])
            return (("completed", "已记录用户人工核对并处理争议；不代表工具重新核验，完成历史保留。")
                    if resolved else ("waiting_input", "争议不在当前目标作用域、已处理或说明无效。"))
        match = _EVIDENCE_RECHECK.fullmatch(text)
        if match:
            status = self.progress_store.recheck_source(user_ref, match[1].lower(), self.research)
            if status is None:
                return "waiting_input", "证据不在当前个人目标范围、没有可复核来源或未配置来源能力。"
            message = {"available": "原来源本次可访问；这不代表 Goal 或里程碑已完成。",
                       "invalid": "来源已失效或撤回；原始记录保留，已引用的验收须重新核验。",
                       "indeterminate": "来源暂不可判断；原始记录保留，已引用的验收待核验。",
                       "authorization_required": "原来源授权缺失或已撤销；已引用的验收受阻，不自动恢复。"}[status]
            return "completed", f"已记录只读来源复核：{message}"
        match = _EVIDENCE_ACK.fullmatch(text)
        if match:
            return (("completed", "已记录对待核验结果的处理说明；该结果不会升级为已核实证据。")
                    if self.progress_store.acknowledge_pending(user_ref, match[1].lower(), match[2]) else
                    ("waiting_input", "证据不存在、不属于你、已处理或说明无效。"))
        match = _TASK_LINK.fullmatch(text)
        if match:
            relation = "dedicated" if match[3] == "专属" else "reference"
            linked = self.personal_task_links.link(user_ref, match[1].lower(), match[2].lower(), relation)
            return (("completed", "已关联现有个人 Task。目标专属提醒随 Goal 暂停/终止；独立参考提醒继续按原 Task 规则运行。必要性须单独核对，专属/独立不表示必要/参考。")
                    if linked else ("waiting_input", "仅本人已确认目标与本人待办个人 Task 可关联；关联类型不可暗中变更。"))
        match = _MILESTONE_CREATE.fullmatch(text)
        if match:
            try:
                milestone = self.progress_store.add(user_ref, match[1].lower(), match[2], match[3])
            except ValueError as exc:
                return "waiting_input", str(exc)
            return (("completed", f"里程碑 {milestone.milestone_id[:8]} 已保存；如目标此前已确认，须重新确认修订版。")
                    if milestone else ("waiting_input", "目标不存在或已进入终态。"))
        match = _MILESTONE_LIST.fullmatch(text)
        if match:
            milestones = self.progress_store.list_for_goal(user_ref, match[1].lower())
            if milestones is None:
                return "waiting_input", "目标不存在或不属于你。"
            return "completed", "\n".join(
                f"{item.milestone_id[:8]}｜{item.title}｜{item.status}｜预期证据：{item.expected_evidence}"
                for item in milestones) or "暂无里程碑。"
        match = _MILESTONE_EVIDENCE.fullmatch(text)
        if match:
            try:
                milestone = self.progress_store.confirm_evidence(user_ref, match[1].lower(), match[2])
            except ValueError as exc:
                return "waiting_input", str(exc)
            return (("completed", f"里程碑 {milestone.milestone_id[:8]} 已记录用户确认证据；不代表工具独立核验。")
                    if milestone else ("waiting_input", "需要本人已确认的目标及尚未核实的里程碑。"))
        match = _COMPLETION.fullmatch(text)
        if match:
            if match[1] == "申请完成目标":
                _, detail = self.progress_store.request_completion(user_ref, match[2].lower())
                return "waiting_input", detail
            return (("completed", "目标已由用户确认完成；后台复查和通知已停用。")
                    if self.progress_store.complete(user_ref, match[2].lower()) else
                    ("waiting_input", "完成请求已失效或条件不足；请重新核对必要任务、交接、当前标准与证据并申请完成。"))
        page_match = _LIST_PAGE.fullmatch(text)
        if text in _LIST or page_match:
            goals = self.store.list(user_ref)
            page = int(page_match[1]) if page_match else 1
            if not goals:
                return ("waiting_input", "目前没有目标；该页不存在。") if page > 1 else (
                    "completed", "目前没有目标。" + _HELP)
            selected = goals[(page - 1) * 10:page * 10]
            if not selected:
                return "waiting_input", f"当前作用域目标共 {len(goals)} 个；第 {page} 页不存在。"
            lines = [f"{goal.goal_id[:8]}｜{goal.title}｜{self._status(goal)}｜更新：{goal.updated_at}"
                     for goal in selected]
            return "completed", f"当前目标｜第 {page} 页／共 {len(goals)} 个：\n" + "\n".join(lines)
        if text in {"确认这个目标", "确认那个目标", "目标怎么样了", "那个目标怎么样了"}:
            goals = self.store.list(user_ref)
            candidates = "、".join(f"{goal.title}（{goal.goal_id[:8]}）" for goal in goals[:5])
            return "waiting_input", ("请提供目标 ID。" + ("候选：" + candidates if candidates else "目前没有目标。"))
        match = _REVIEW_SCHEDULE.fullmatch(text)
        if match:
            goal_id, cadence_label, local_time, zone = match.groups()
            cadence = "daily" if cadence_label == "每天" else "weekly"
            weekday = _REVIEW_WEEKDAY.get(cadence_label)
            try:
                schedule = self.review_store.create_schedule_request(
                    user_ref, goal_id.lower(), cadence, weekday, local_time, zone)
            except ValueError as exc:
                return "waiting_input", str(exc)
            return (("completed", "已记录复查计划请求；请先发送“预览目标复查授权 ID”，再单独确认授权。授权前不会定时运行或通知。\n" +
                     self._format(self.store.get(user_ref, goal_id.lower())))
                    if schedule else ("waiting_input", "仅本人已确认且未暂停/终止的目标可启用定时复查。"))
        match = re.fullmatch(r"预览目标复查授权 ([0-9a-fA-F]{8})", text)
        if match:
            preview = self.review_store.preview_authorization(user_ref, match[1].lower())
            if not preview:
                return "waiting_input", "仅已确认且有有效复查计划请求的本人目标可申请授权；还须未逾期的明确带时区期限或无期限，模糊期限须先确认。"
            approval_id, request = preview
            budget = ("预算限制（不新增来源或模型外发授权）：" + json.dumps(request["execution_policy"], ensure_ascii=False) + "。"
                      if isinstance(request, dict) and request.get("execution_policy") is not None else
                      "模型调用与费用预算未配置，真实模型路径不能凭此次复查授权放行。")
            rhythm = (f"每天 {request['local_time']}" if request["cadence"] == "daily"
                      else f"每周{('一','二','三','四','五','六','日')[request['weekday']]} {request['local_time']}")
            return "waiting_input", (
                f"授权预览：仅目标 {match[1].lower()}；{rhythm} {request['timezone']}；"
                "Goal Review 工作流只读 AI Research，仍需独立有效的 Research Capability Grant；"
                "允许企业微信主动发送复查摘要；授权有效期 90 天。"
                + budget +
                f"如同意，请在 10 分钟内发送：确认目标复查授权 {approval_id}。")
        match = re.fullmatch(r"确认目标复查授权 ([0-9a-fA-F]{8})", text)
        if match:
            schedule_id = self.review_store.confirm_authorization(user_ref, match[1].lower())
            return (("completed", f"Goal Review 工作流已授权并启用计划（{schedule_id[:8]}）。复查仍受 Research Grant 与当前 Goal 状态约束。")
                    if schedule_id else ("waiting_input", "授权已过期、目标或计划有变化，或不属于你；请重新预览。"))
        match = re.fullmatch(r"停用目标复查 ([0-9a-fA-F]{8})", text)
        if match:
            disabled = self.review_store.cancel_schedule_request(user_ref, match[1].lower())
            return (("completed", "已停用目标复查，撤回工作流授权和计划请求。") if disabled else
                    ("waiting_input", "没有可撤回的复查计划请求，或该目标不属于你。"))
        match = _REVIEW.fullmatch(text)
        if match:
            goal_id, label, summary, next_step = match.groups()
            try:
                review = self.review_store.record(user_ref, goal_id.lower(),
                    _REVIEW_STATUS[label], summary.strip(), next_step.strip())
            except ValueError as exc:
                return "waiting_input", str(exc)
            return (("completed", f"已记录人工复查（{label}）。\n"
                     f"总结：{review.summary}\n下一步：{review.next_step}")
                    if review else ("waiting_input", "仅已确认且未暂停/终止的目标可记录复查，且内容不得包含敏感信息。"))
        if text == "项目进展" and self.store.project_id is not None:
            goals = self.store.list(user_ref)
            if not goals:
                return "completed", "当前项目没有 Goal 或 Task。下一步：由用户提出项目目标与完成标准。"
            lines = []
            for goal in goals:
                tasks = self.task_store.list_for_goal(user_ref, goal.goal_id[:8]) or ()
                if not tasks:
                    next_step = "由用户确认目标与完成标准" if goal.status == "draft" else "由用户明确下一项 Task"
                else:
                    open_tasks = [task for task in tasks if self._task_status(task) not in ("已完成", "已取消")]
                    awaiting = next((task for task in open_tasks
                                     if self._task_status(task) == "待核验"), None)
                    next_step = (f"先查看 Task {awaiting.task_id[:8]} 的交接结果；有可访问交付再独立核验，没有则需取得新交付"
                                 if awaiting else
                                 f"由用户核对 Task {open_tasks[0].task_id[:8]} 的下一步与证据"
                                 if open_tasks else "由用户核对完成证据及目标状态")
                task_lines = "；".join(
                    f"{task.title}（{task.task_id[:8]}，{self._task_status(task)}，"
                    f"有效用户证据 {sum(item.valid for item in (self.task_store.evidence(user_ref, task.task_id[:8]) or ()))} 项"
                    + (f"，阻碍：{task.block_reason}" if task.block_reason else "") + "）"
                    for task in tasks) or "暂无"
                lines.append(f"- Goal {goal.title}（{goal.goal_id[:8]}，{self._status(goal)}）｜"
                             f"Task：{task_lines}｜下一步责任：用户｜下一步：{next_step}。")
            return "completed", "当前项目进展（仅当前项目记录；完成须核对证据）：\n" + "\n".join(lines)
        scope_tasks = _SCOPE_TASK_LIST.fullmatch(text)
        if scope_tasks:
            page = int(scope_tasks[1]) if scope_tasks[1] else 1
            tasks = [(goal, task) for goal in self.store.list(user_ref)
                     for task in (self.task_store.list_for_goal(user_ref, goal.goal_id[:8]) or ())]
            if not tasks:
                return ("completed", "当前作用域没有目标任务。") if page == 1 else (
                    "waiting_input", "当前作用域没有目标任务；该页不存在。")
            selected = tasks[(page - 1) * 10:page * 10]
            if not selected:
                return "waiting_input", f"当前作用域任务共 {len(tasks)} 项；第 {page} 页不存在。"
            lines = [f"{task.task_id[:8]}｜{task.title}｜{self._task_status(task)}｜"
                     f"目标 {goal.title}（{goal.goal_id[:8]}）｜更新：{task.updated_at}"
                     for goal, task in selected]
            return "completed", f"当前作用域任务｜第 {page} 页／共 {len(tasks)} 项：\n" + "\n".join(lines)
        task_response = self._handle_task(user_ref, text)
        if task_response is not None:
            return task_response
        match = _CREATE.fullmatch(text)
        if match:
            title = match[1].strip()
            if not 1 <= len(title) <= 80:
                return "waiting_input", "目标名称须为 1–80 字。"
            goal = self.store.create(user_ref, title)
            return "completed", "已创建草稿，尚未执行或通知。\n" + self._format(goal)
        match = _DETAIL.fullmatch(text)
        if match:
            goal = self.store.get(user_ref, match[1].lower())
            return (("completed", self._format(goal)) if goal else
                    ("waiting_input", "未找到该目标，请先说“列出目标”。"))
        match = _FIELD.fullmatch(text)
        if match:
            value = match[3].strip()
            if not 1 <= len(value) <= (80 if match[2] == "名称" else 200):
                return "waiting_input", "名称须为 1–80 字，其他字段须为 1–200 字。"
            if match[2] == "完成计划":
                if value not in {"里程碑", "无里程碑"}:
                    return "waiting_input", "完成计划须明确为里程碑或无里程碑。"
                value = "direct" if value == "无里程碑" else "milestones"
            try:
                goal = self.store.set_field(user_ref, match[1].lower(),
                                            _FIELD_NAME[match[2]], value)
            except ValueError as exc:
                return "waiting_input", str(exc)
            return (("completed", "已保存修改；修改后的目标须重新确认。\n" + self._format(goal))
                    if goal else ("waiting_input", "未找到可修改的目标。"))
        match = _ACTION.fullmatch(text)
        if match:
            action, short_id = match[1], match[2].lower()
            if action == "确认目标":
                goal, error = self.store.confirm(user_ref, short_id)
                return (("waiting_input", error) if error else
                        ("completed", "已确认目标；这不会授予工具、Task 或后台权限。\n" +
                         self._format(goal)))
            if action == "暂停目标":
                goal = self.store.pause(user_ref, short_id)
                return (("completed", "已暂停目标。\n" + self._format(goal)) if goal else
                        ("waiting_input", "仅已确认的目标可暂停。"))
            if action == "恢复目标":
                goal = self.store.resume(user_ref, short_id)
                return (("completed", "已恢复目标；后台推进仍未启用。\n" + self._format(goal))
                        if goal else ("waiting_input", "目标未暂停、未重新确认或已终止。"))
            if action == "终止目标":
                goal = self.store.request_termination(user_ref, short_id)
                return (("waiting_input", f"终止后不能恢复“{goal.title}”。10 分钟内回复“确认终止目标 {short_id}”完成终止。")
                        if goal else ("waiting_input", "未找到可终止的目标。"))
            goal = self.store.terminate(user_ref, short_id)
            return (("completed", "已终止目标。\n" + self._format(goal)) if goal else
                    ("waiting_input", "请先发送“终止目标 ID”预览影响；确认仅在 10 分钟内有效。"))
        return "waiting_input", _HELP














