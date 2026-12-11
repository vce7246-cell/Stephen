"""Shared control command classification and preview."""

import json
import re
from datetime import datetime, timedelta, timezone

from runtime.cli.state import control_revision
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.memory.service import match_memory_target, memory_scope_conflict, previous_memory_correction
from runtime.memory.store import MemoryStore
from runtime.router.service import AgentRouter
from runtime.scope.store import ScopeStore


_READ = ("指令状态", "ASSISTANT 状态", "当前项目上下文", "当前模式", "状态版本", "列出项目", "列出目标", "我的目标", "列出当前任务", "项目进展", "模型路径", "研究来源授权", "最近模型路由", "回答模型", "规划模型", "项目问答模型", "首选问答授权",
         "列出项目记忆", "列出我的记忆", "列出我的偏好", "你记得我什么")
_READ_PREFIX = ("预览项目任务预算 ", "项目任务预算 ", "准备项目任务 ", "项目任务执行详情 ", "生成开发计划：", "请为当前项目制定开发计划：", "修改开发计划 ", "开发计划详情 ", "列出目标 页 ", "我的目标 页 ", "列出我的记忆 页 ", "列出我的偏好 页 ", "你记得我什么 页 ",
                "列出项目记忆 页 ", "目标预算 ", "目标详情 ", "目标证据详情 ", "列出当前任务 页 ", "列出目标任务 ", "目标任务详情 ",
                "列出里程碑 ", "委派详情 ", "核验委派回执 ", "任务执行建议 ",
                "查看当前依据", "查看归档项目记忆 ", "查看归档项目目标 ",
                "查看归档项目目标详情 ", "查看归档项目任务详情 ",
                "查看归档项目决策版本 ",
                "查看项目决策版本 ")
_WRITE_PREFIX = ("确认项目任务预算 ", "撤回项目任务预算 ", "执行项目任务 ", "取消项目任务执行 ", "采用开发计划 ", "取消开发计划 ", "导入项目文件资料 ", "取消项目文件导入", "拒绝项目文件导入", "更新项目上下文：", "撤回项目上下文 ", "取消项目上下文更新", "创建项目：", "创建项目:", "进入项目 ", "归档项目 ",
                 "创建目标：", "创建目标:", "设置目标预算 ", "设置目标 ", "确认目标 ",
                 "暂停目标 ", "恢复目标 ", "终止目标 ", "确认终止目标 ",
                 "创建目标任务 ", "开始目标任务 ", "完成目标任务 ",
                 "取消目标任务 ", "阻塞目标任务 ", "记录任务证据 ",
                 "添加任务依赖 ", "移除任务依赖 ",
                 "标记任务证据失效 ", "提出任务证据争议 ",
                 "确认任务争议已处理 ", "确认操作 ",
                 "创建里程碑 ", "确认里程碑 ", "申请完成目标 ",
                 "设置任务必要性 ", "设置关联任务必要性 ", "关联里程碑任务 ", "确认目标直接证据 ",
                 "确认完成目标 ", "确认待核验证据 ", "标记目标证据失效 ",
                 "复核目标证据 ", "提出目标证据争议 ",
                 "确认目标争议已处理 ", "预览任务委派 ", "确认任务委派 ",
                 "登记委派回传 ", "核验委派回传 ", "驳回委派回传 ",
                 "取消任务委派 ", "登记委派产物 ", "核验委派产物 ", "撤回委派产物 ", "申请启用目标复查 ", "预览目标复查授权 ", "确认目标复查授权 ",
                 "停用目标复查 ", "复查目标 ", "关联个人任务 ",
                 "确认规划备用模型 ", "确认项目问答授权 ", "确认研究来源授权 ", "确认独立回答授权 ", "确认独立规划授权 ", "确认首选问答授权 ", "记住项目决策 ", "记住项目知识 ",
                 "修正项目记忆 ", "撤回项目记忆 ", "删除项目记忆 ",
                 "记住", "以后", "从现在开始", "把这个偏好改成",
                 "修正记忆 ", "不要再记", "删除记忆 ", "停用记忆 ")
_WRITE = ("确认", "确认执行", "好的，就这样", "进入个人模式", "停用规划备用模型", "停用项目问答", "停用研究来源授权", "预览研究来源授权", "预览独立回答授权",
          "预览独立规划授权", "停用独立规划模型", "预览首选问答授权", "停用首选问答授权", "默认规划模型 本地", "默认规划模型 独立",
          "停用独立回答模型", "默认回答模型 本地", "默认回答模型 独立",
          "预览项目问答授权", "预览项目问答授权 独立", "预览规划备用模型",
          "标记当前项目敏感", "恢复当前项目普通")


_READ_PREFIX += ('查看技术细节：',)
_WRITE_PREFIX += ('启用会话上下文问答 ',)
_WRITE += ('停用会话上下文问答',)


def command_kind(command):
    if (command in _READ or command.startswith(_READ_PREFIX)
            or re.fullmatch(r"(?:目标详情|目标任务详情|委派详情|核验委派回执)\s*[0-9a-fA-F]{8}", command)):
        return "read"
    if (command in _WRITE or command.startswith(_WRITE_PREFIX)
            or re.fullmatch(r"进入项目[0-9a-fA-F]{8}", command)
            or re.fullmatch(r"(?:忘掉|忘记|别再记(?:住)?).+", command)
            or re.fullmatch(r"(?:把|将).+(?:记忆|偏好|决策|知识)(?:改成|改为|更正为).+", command)
            or previous_memory_correction(command)):
        return "write"
    return None


def preview_control(db, user_ref, command):
    if command_kind(command) != "write" or len(command) > 16000:
        raise ValueError("only supported write commands can be previewed")
    project = ScopeStore(db).current(user_ref)
    scope = project.project_id if project else "personal"
    mode = f"项目｜{project.name}（{scope}）" if project else "个人"
    target = "由控制网关在确认时核对指令及对象；预览不会执行。"
    if command.startswith(("确认项目任务预算 ", "撤回项目任务预算 ")):
        from runtime.scope.task_execution import ProjectTaskExecution
        from runtime.scope.task_budget import ProjectTaskBudget
        if project is None:
            raise ValueError("current project required")
        bid = command.split(" ",1)[1]
        service = ProjectTaskExecution(ScopeStore(db))
        if command.startswith("确认"):
            ProjectTaskBudget(service).pending(user_ref,project.project_id,bid,datetime.now(timezone.utc))
        target = json.dumps(service.budget_detail(user_ref,project.project_id,bid),ensure_ascii=False)
        return mode, scope, control_revision(db,user_ref), target
    if command.startswith("执行项目任务 "):
        from runtime.scope.task_execution import ProjectTaskExecution
        if project is None:
            raise ValueError("current project required")
        target = ProjectTaskExecution(ScopeStore(db)).impact(user_ref, project.project_id, command[len("执行项目任务 "):])
        return mode, scope, control_revision(db,user_ref), target
    if command.startswith("采用开发计划 "):
        from runtime.scope.planning import ProjectPlanService
        if project is None:
            raise ValueError("current project required")
        target = ProjectPlanService(ScopeStore(db)).impact(user_ref, project.project_id, command[len("采用开发计划 "):])
        return mode, scope, control_revision(db, user_ref), target
    if command.startswith("取消开发计划 "):
        return mode, scope, control_revision(db, user_ref), "取消计划及其确认，不创建 Goal／Task"
    if command.startswith("导入项目文件资料 "):
        from runtime.scope.files import ProjectFileService
        if project is None:
            raise ValueError("current project required")
        target = ProjectFileService(ScopeStore(db)).import_impact(user_ref, project.project_id, command[len("导入项目文件资料 "):])
        return mode, scope, control_revision(db, user_ref), target
    if command in ("取消项目文件导入", "拒绝项目文件导入"):
        return mode, scope, control_revision(db, user_ref), "取消本会话的文件导入预览，不修改项目资料"
    if command.startswith(("更新项目上下文：", "撤回项目上下文 ")):
        if project is None:
            raise ValueError("current project required")
        target = ScopeStore(db).context_impact(user_ref, project.project_id, command)
        return mode, scope, control_revision(db, user_ref), target
    if command == "取消项目上下文更新":
        return mode, scope, control_revision(db, user_ref), "取消当前会话待确认的项目资料操作，不修改资料"
    if command.startswith("设置目标预算 "):
        if project is not None:
            raise ValueError("personal Goal budget required")
        from runtime.goals.execution import GoalExecutionControl
        match = re.fullmatch(r"设置目标预算 ([0-9a-fA-F]{8})[：:]\s*(.+)", command)
        if not match:
            raise ValueError("invalid budget command")
        try:
            proposal = GoalExecutionControl(db).proposed_policy(
                user_ref, match[1].lower(), json.loads(match[2]), datetime.now(timezone.utc))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid budget policy: " + str(exc)) from exc
        if proposal is None:
            raise ValueError("active authorized Goal required")
        target = (f"Goal {proposal['goal_id'][:8]}｜预算与周期回顾配置："
                  f"{json.dumps(proposal['current'], ensure_ascii=False)} → "
                  f"{json.dumps(proposal['proposed'], ensure_ascii=False)}；"
                  "三项预算独立；不重置用量，不新增数据／模型／通知权限。周期沿用已授权复查计划。")
        return mode, scope, control_revision(db, user_ref), target
    natural_withdraw = re.fullmatch(r"(?:忘掉|忘记|别再记(?:住)?)(.+)", command)
    natural_correct = re.fullmatch(
        r"(?:把|将)(.+?(?:记忆|偏好|决策|知识))(?:改成|改为|更正为)(.+)", command) or previous_memory_correction(command)
    if command.startswith("确认操作 "):
        code = re.fullmatch(r"确认操作 ([0-9a-fA-F]{8})", command)
        row = (db.execute("SELECT command,project_id,expires_at FROM natural_control_approvals "
                          "WHERE user_ref=? AND approval_code=? AND status='pending'",
                          (user_ref, code[1].lower())).fetchone() if code else None)
        if (row is None or row["project_id"] != (project.project_id if project else None)
                or datetime.now(timezone.utc) >= datetime.fromisoformat(row["expires_at"])):
            raise ValueError("natural action preview unavailable")
        target = f"待确认动作：{row['command']}；仅原会话可确认，状态变化时失效。"
        if row["command"].startswith("进入项目 "):
            selected = [item for item in ScopeStore(db).projects(user_ref)
                        if item.project_id[:8] == row["command"].split()[-1]
                        and item.status == "active"]
            if len(selected) != 1:
                raise ValueError("project unavailable")
            target += f"目标项目：{selected[0].name}（{selected[0].project_id[:8]}）。"
        elif row["command"].startswith("设置目标 "):
            target += "确认后产生新 Goal 修订，旧复查授权及待核验证据失效，需重新确认。"
        elif row["command"].startswith("创建目标任务 "):
            target += "确认后只创建待办 Task，不执行或委派。"
        elif row["command"].startswith(("添加任务依赖 ", "移除任务依赖 ")):
            target += preview_control(db, user_ref, row["command"])[-1]
    if (command in ("预览首选问答授权", "停用首选问答授权")
            or command.startswith("确认首选问答授权 ")):
        if project is not None and command != "停用首选问答授权":
            raise ValueError("personal mode required for primary response authorization")
        target = ("个人首选普通问答：仅当次问题；CPA 可继续转发上游，"
                  "不授予工具、项目、历史或通知权限。")
        if command.startswith("确认首选问答授权 "):
            code = re.fullmatch(r"确认首选问答授权 ([0-9a-fA-F]{8})", command)
            rows = db.execute("SELECT approval_code,requested_at FROM personal_primary_response_access "
                              "WHERE user_ref=? AND status='pending'", (user_ref,)).fetchall()
            if (len(rows) != 1 or not code or rows[0]["approval_code"] != code[1].lower()
                    or datetime.now(timezone.utc) - datetime.fromisoformat(
                        rows[0]["requested_at"]) > timedelta(minutes=10)):
                raise ValueError("primary response approval unavailable")
        if command == "停用首选问答授权":
            target += "｜撤销授权并阻断后续无工具模型问答。"
    elif command in ("预览独立回答授权", "停用独立回答模型",
                   "默认回答模型 本地", "默认回答模型 独立") or command.startswith("确认独立回答授权 "):
        from runtime.harness.response_access import PersonalResponseAccess
        if project is not None and command != "停用独立回答模型":
            raise ValueError("personal mode required for response model choice")
        target = "个人普通回答模型：本地或独立 HTTPS；独立路径仅接收当前问题，可能产生费用。"
        if command.startswith("确认独立回答授权 "):
            code = re.fullmatch(r"确认独立回答授权 ([0-9a-fA-F]{8})", command)
            rows = db.execute("SELECT approval_code,requested_at FROM personal_response_model_access "
                              "WHERE user_ref=? AND status='pending'", (user_ref,)).fetchall()
            if (len(rows) != 1 or not code or rows[0]["approval_code"] != code[1].lower()
                    or datetime.now(timezone.utc) - datetime.fromisoformat(
                        rows[0]["requested_at"]) > timedelta(minutes=10)):
                raise ValueError("response model approval unavailable")
        if command == "停用独立回答模型":
            target += "｜撤销授权并恢复本地默认。"
    elif command in ("预览独立规划授权", "停用独立规划模型",
                    "默认规划模型 本地", "默认规划模型 独立") or command.startswith("确认独立规划授权 "):
        if project is not None and command != "停用独立规划模型":
            raise ValueError("personal mode required for planning model choice")
        target = "个人规划模型：独立 HTTPS 路径仅接收当前请求和能力标识，可能产生费用。"
        if command.startswith("确认独立规划授权 "):
            code = re.fullmatch(r"确认独立规划授权 ([0-9a-fA-F]{8})", command)
            rows = db.execute("SELECT approval_code,requested_at FROM personal_planning_model_access "
                              "WHERE user_ref=? AND status='pending'", (user_ref,)).fetchall()
            if (len(rows) != 1 or not code or rows[0]["approval_code"] != code[1].lower()
                    or datetime.now(timezone.utc) - datetime.fromisoformat(
                        rows[0]["requested_at"]) > timedelta(minutes=10)):
                raise ValueError("planning model approval unavailable")
        if command == "停用独立规划模型":
            target += "｜撤销授权并恢复本地默认。"
    elif command in ("预览研究来源授权", "停用研究来源授权") or command.startswith("确认研究来源授权 "):
        from runtime.ai_research.grants import ResearchSourceAccess
        from runtime.workflows.definitions import AI_RESEARCH_BRIEFING_ID
        if project is not None and command != "停用研究来源授权":
            raise ValueError("personal mode required for research source authorization")
        access = ResearchSourceAccess(db)
        sources = "、".join(f"{s.source_id}（{s.endpoint}）" for s in access.catalog.sources)
        target = f"AI Research 固定来源只读访问：{sources}｜有效期 90 天｜无通知权限。"
        if command == "停用研究来源授权":
            target += "｜撤销本人所有 AI Research 来源 Grant 与待确认预览。"
        if command.startswith("确认研究来源授权 "):
            code = re.fullmatch(r"确认研究来源授权 ([0-9a-fA-F]{8})", command)
            rows = db.execute("SELECT grant_id,expires_at FROM automation_grants "
                              "WHERE user_ref=? AND workflow_id=? AND status='draft' "
                              "AND substr(grant_id,1,8)=?",
                              (user_ref, AI_RESEARCH_BRIEFING_ID,
                               code[1].lower() if code else None)).fetchall()
            if len(rows) != 1 or datetime.fromisoformat(rows[0]["expires_at"]) <= datetime.now(timezone.utc):
                raise ValueError("research source approval unavailable")
            target += f"｜待确认 Grant：{rows[0]['grant_id']}"
    elif command.startswith(("创建目标：", "创建目标:")):
        title = command.split("：", 1)[-1] if "：" in command else command.split(":", 1)[-1]
        title = title.strip()
        if not 1 <= len(title) <= 80:
            raise ValueError("Goal title must be 1-80 characters")
        target = f"拟创建 Goal 草稿：{title}｜不会启动复查或通知。"
    elif command == "进入个人模式":
        target = "拟切回个人模式｜保留项目资料和历史；不执行任务或恢复任何授权。"
    elif command.startswith(("创建项目：", "创建项目:")):
        name = command.split("：", 1)[-1] if "：" in command else command.split(":", 1)[-1]
        name = name.strip()
        if not name or len(name) > 80 or any(
                item.name == name for item in ScopeStore(db).projects(user_ref)):
            raise ValueError("project name must be unique and at most 80 characters")
        target = f"拟创建项目：{name}｜创建后仍保持当前模式，需单独进入项目。"
    elif command.startswith(("进入项目", "归档项目 ")):
        archive = command.startswith("归档项目 ")
        reference = command[len("归档项目 " if archive else "进入项目"):].strip()
        matches = [item for item in ScopeStore(db).projects(user_ref)
                   if item.project_id.startswith(reference) or item.name == reference]
        if len(matches) != 1 or matches[0].status != "active":
            raise ValueError("project ambiguous or archived")
        target = f"目标项目：{matches[0].name}（{matches[0].project_id}）"
        if archive:
            target += "｜归档将暂停该项目中已确认的 Goal、停用项目模型授权、取消待执行交接；若当前在此项目则返回个人模式，历史资料保留。"
        else:
            target += "｜仅切换当前项目，不执行任务或授予模型、文件访问权限。"
    elif command in ("标记当前项目敏感", "恢复当前项目普通"):
        if project is None:
            raise ValueError("current project required")
        target = (f"项目：{project.name}（{project.project_id}）｜当前："
                  f"{'敏感' if project.sensitivity == 'sensitive' else '普通'}｜"
                  + ("标记后停用项目模型授权并取消待执行委派；本地执行器会停止。"
                     if command == "标记当前项目敏感" else "恢复后需重新授权模型。"))
    elif command.startswith(("确认任务委派 ", "登记委派回传 ", "核验委派回传 ",
                             "驳回委派回传 ", "取消任务委派 ")):
        if project is None:
            raise ValueError("current project required for handoff")
        confirm = re.fullmatch(r"确认任务委派 ([0-9a-fA-F]{8})", command)
        handoff = re.match(
            r"^(?:登记委派回传|核验委派回传|驳回委派回传|取消任务委派) "
            r"([0-9a-fA-F]{8})(?:\s|[：:]|$)", command)
        if confirm:
            row = db.execute("SELECT * FROM agent_handoffs WHERE user_ref=? AND project_id=? "
                             "AND approval_code=? AND status='pending'",
                             (user_ref, scope, confirm[1].lower())).fetchone()
        else:
            row = AgentRouter(db).detail(user_ref, scope, handoff[1].lower()) if handoff else None
        if row is None:
            raise ValueError("handoff unavailable in current project")
        target = (f"交接：{row['handoff_id'][:8]}｜{row['executor']}｜{row['status']}｜"
                  f"Task：{row['task_title']}（{row['task_id'][:8]}）｜完成标准：{row['task_criteria']}")
    elif command.startswith(("登记委派产物 ", "核验委派产物 ", "撤回委派产物 ")):
        if project is None:
            raise ValueError("current project required for artifact")
        register = re.fullmatch(r"登记委派产物 ([0-9a-fA-F]{8})[：:]\s*(.+)", command)
        change = re.fullmatch(r"(?:核验委派产物|撤回委派产物) ([0-9a-fA-F]{8})[：:]\s*(.+)", command)
        from runtime.router.artifacts import AgentArtifactStore
        store = AgentArtifactStore(db)
        if register:
            row = AgentRouter(db).detail(user_ref, scope, register[1].lower())
            if row is None:
                raise ValueError("handoff unavailable in current project")
            target = (f"交接：{row['handoff_id'][:8]}｜Task：{row['task_title']}（{row['task_id'][:8]}）｜"
                      f"工作树相对文件：{register[2]}｜记录交接关联与 SHA-256；文件作者、代码与测试仍需独立核验。")
        elif change:
            row = store._artifact(user_ref, scope, change[1].lower())
            if row is None:
                raise ValueError("artifact unavailable in current project")
            target = (f"产物：{row['artifact_id'][:8]}｜交接：{row['handoff_id'][:8]}｜"
                      f"Task：{row['task_id'][:8]}｜文件：{row['relative_path']}｜"
                      f"状态：{store._integrity(row)}｜说明：{change[2]}")
        else:
            raise ValueError("invalid artifact command")
    elif command.startswith("确认目标复查授权 "):
        code = re.fullmatch(r"确认目标复查授权 ([0-9a-fA-F]{8})", command)
        rows = db.execute(
            "SELECT a.*,r.cadence,r.weekday,r.local_time,r.timezone, "
            "r.status AS request_status,r.updated_at AS request_updated "
            "FROM goal_review_approvals a JOIN goal_schedule_requests r "
            "ON r.goal_id=a.goal_id AND r.user_ref=a.user_ref "
            "WHERE a.user_ref=? AND substr(a.approval_id,1,8)=? AND a.status='pending'",
            (user_ref, code[1].lower() if code else None)).fetchall()
        goal = (GoalStore(db, project.project_id if project else None).get(
            user_ref, rows[0]["goal_id"][:8]) if len(rows) == 1 else None)
        if (goal is None or goal.goal_id != rows[0]["goal_id"]
                or goal.status != "confirmed" or goal.revision != rows[0]["goal_revision"]
                or rows[0]["request_status"] != "requested"
                or rows[0]["request_updated"] != rows[0]["request_updated_at"]
                or datetime.fromisoformat(rows[0]["expires_at"]) <= datetime.now(timezone.utc)):
            raise ValueError("Goal review approval unavailable in current scope")
        rhythm = ("每天" if rows[0]["cadence"] == "daily" else
                  f"每周{('一','二','三','四','五','六','日')[rows[0]['weekday']]}")
        target = (f"Goal：{goal.title}（{goal.goal_id[:8]}；{goal.status}）｜"
                  f"复查：{rhythm} {rows[0]['local_time']} {rows[0]['timezone']}｜"
                  "确认将启用只读 AI Research 复查并允许企业微信发送摘要；"
                  f"审批到期：{rows[0]['expires_at']}。")
    elif natural_withdraw or natural_correct:
        if memory_scope_conflict(command, project is not None):
            raise ValueError("memory belongs to a different mode")
        records = (ScopeStore(db).memories(user_ref, project.project_id) if project else
                   MemoryStore(db).list(user_ref))
        record = match_memory_target(records, (natural_withdraw or natural_correct)[1])
        if record is None:
            raise ValueError("memory ambiguous or unavailable in current scope")
        key = record["key"] if project else record.key
        value = record["value"] if project else record.value
        target = f"{'项目' if project else '个人'}记忆：{key}：{value}"
        if natural_correct:
            target += f"｜拟修改为：{natural_correct[2].strip()}"
        else:
            target += "｜拟撤回，后续 Context 不再使用。"
    elif (command.startswith(("记住", "以后", "从现在开始", "把这个偏好改成",
                              "修正记忆 ", "不要再记", "删除记忆 ", "停用记忆 "))
          and not command.startswith(("记住项目决策 ", "记住项目知识 "))):
        if project is not None:
            raise ValueError("personal mode required for memory")
        match = re.fullmatch(r"(?:修正记忆|删除记忆|停用记忆)\s+([0-9a-fA-F-]{36})(?:[：:].*)?", command)
        if match:
            row = MemoryStore(db).preview_row(user_ref, match[1].lower())
            if row is None or row["status"] != "active":
                raise ValueError("personal memory unavailable")
            target = f"个人记忆：{row['category']}｜{row['key']}：{row['value']}"
    elif command.startswith(("修正项目记忆 ", "撤回项目记忆 ", "删除项目记忆 ")):
        if project is None:
            raise ValueError("current project required for memory")
        pattern = (r"修正项目记忆 ([0-9a-fA-F-]{36})[：:]\s*.+"
                   if command.startswith("修正项目记忆 ")
                   else r"(?:撤回|删除)项目记忆 ([0-9a-fA-F-]{36})")
        match = re.fullmatch(pattern, command)
        record = ScopeStore(db).memory_preview_row(
            user_ref, scope, match[1].lower() if match else None,
            active_only=not command.startswith("删除项目记忆 "))
        if record is None:
            raise ValueError("project memory unavailable in current project")
        target = f"项目记忆：{record['category']}｜{record['key']}（{record['memory_id']}）"
    elif command.startswith(("标记任务证据失效 ", "提出任务证据争议 ",
                             "确认任务争议已处理 ")):
        match = re.fullmatch(
            r"(?:标记任务证据失效|提出任务证据争议|确认任务争议已处理) "
            r"([0-9a-fA-F]{8})[：:]\s*(.+)", command)
        if not match:
            raise ValueError("invalid Task evidence request")
        if command.startswith("确认任务争议已处理 "):
            rows = db.execute(
                "SELECT d.dispute_id,t.title,t.task_id FROM task_evidence_disputes d "
                "JOIN personal_goal_tasks t ON t.task_id=d.task_id "
                "JOIN personal_goals g ON g.goal_id=d.goal_id "
                "WHERE d.user_ref=? AND substr(d.dispute_id,1,8)=? "
                "AND d.status='open' AND g.project_id IS ?",
                (user_ref, match[1].lower(), project.project_id if project else None)).fetchall()
            if len(rows) != 1:
                raise ValueError("Task dispute unavailable in current scope")
            target = f"Task：{rows[0]['title']}（{rows[0]['task_id'][:8]}）｜争议：{rows[0]['dispute_id'][:8]}"
        else:
            rows = db.execute(
                "SELECT e.evidence_id,t.title,t.task_id,t.status AS task_status,"
                "e.valid,g.status AS goal_status,c.confirmed_at FROM goal_evidence e "
                "JOIN personal_goal_tasks t ON t.task_id=e.task_id "
                "JOIN personal_goals g ON g.goal_id=t.goal_id "
                "LEFT JOIN goal_completions c ON c.goal_id=g.goal_id "
                "WHERE e.user_ref=? AND substr(e.evidence_id,1,8)=? "
                "AND g.project_id IS ?",
                (user_ref, match[1].lower(), project.project_id if project else None)).fetchall()
            if len(rows) != 1:
                raise ValueError("Task evidence unavailable in current scope")
            row = rows[0]
            if command.startswith("标记任务证据失效 "):
                eligible = (row["valid"] and row["goal_status"] == "confirmed"
                            and not row["confirmed_at"]
                            and row["task_status"] in ("in_progress", "blocked", "completed"))
            else:
                eligible = (row["valid"] and row["confirmed_at"]
                            and row["task_status"] == "completed" and not db.execute(
                                "SELECT 1 FROM task_evidence_disputes WHERE evidence_id=? "
                                "AND status='open'", (row["evidence_id"],)).fetchone())
            if not eligible:
                raise ValueError("Task evidence action unavailable in current scope")
            target = (f"Task：{rows[0]['title']}（{rows[0]['task_id'][:8]}）｜"
                      f"证据：{rows[0]['evidence_id'][:8]}｜"
                      f"{'有效' if rows[0]['valid'] else '已失效'}")
    elif command.startswith("关联里程碑任务 "):
        from runtime.goals.progress import GoalProgressStore
        match = re.fullmatch(r"关联里程碑任务 ([0-9a-fA-F]{8}) ([0-9a-fA-F]{8})", command)
        goals = GoalStore(db, project.project_id if project else None)
        milestone = GoalProgressStore(db, goals)._row(user_ref, match[1].lower()) if match else None
        task = GoalTaskStore(db, goals).get(user_ref, match[2].lower()) if match else None
        if not milestone or not task or task.goal_id != milestone["goal_id"]:
            raise ValueError("Task and milestone must belong to the same scoped Goal")
        target = (f"Task：{task.title}（{task.task_id[:8]}） → 里程碑：{milestone['title']}；"
                  "关联后须重确认Goal及标准覆盖，不自动完成任务或里程碑。")
    elif command.startswith("设置任务必要性 "):
        match = re.fullmatch(r"设置任务必要性 ([0-9a-fA-F]{8})[：:]\s*(必要|参考)", command)
        task = (GoalTaskStore(db, GoalStore(db, project.project_id if project else None)).get(
            user_ref, match[1].lower()) if match else None)
        if task is None:
            raise ValueError("Task unavailable in current scope")
        target = (f"Task：{task.title}（{task.task_id[:8]}）｜完成标准：{task.success_criteria}；"
                  f"拟设为{match[2]}，会要求Goal重新确认并重新核对标准覆盖及原完成证据。")
    elif command.startswith(("添加任务依赖 ", "移除任务依赖 ")):
        match = re.fullmatch(
            r"(?:添加|移除)任务依赖 ([0-9a-fA-F]{8}) ([0-9a-fA-F]{8})", command)
        tasks = GoalTaskStore(db, GoalStore(db, project.project_id if project else None))
        task = tasks.get(user_ref, match[1].lower()) if match else None
        prerequisite = tasks.get(user_ref, match[2].lower()) if match else None
        if not task or not prerequisite or task.goal_id != prerequisite.goal_id:
            raise ValueError("Task dependency unavailable in current scope")
        target = (f"Task：{task.title}（{task.task_id[:8]}；{task.status}）｜"
                  f"前置任务：{prerequisite.title}（{prerequisite.task_id[:8]}；"
                  f"{prerequisite.status}）")
    else:
        match = re.match(r"^(?:开始目标任务|完成目标任务|取消目标任务|阻塞目标任务|记录任务证据|预览任务委派|任务执行建议) ([0-9a-fA-F]{8})", command)
        if match:
            task = GoalTaskStore(db, GoalStore(db, project.project_id if project else None)).get(
                user_ref, match[1].lower())
            if task is None:
                raise ValueError("Task unavailable in current scope")
            target = f"Task：{task.title}（{task.task_id[:8]}；{task.status}）｜完成标准：{task.success_criteria}"
            if command.startswith("预览任务委派 "):
                if project is not None and project.sensitivity == "sensitive":
                    raise ValueError("sensitive project cannot delegate to an external Agent")
                target += f"｜拟交给：{command.rsplit(' ', 1)[-1]}；此步将创建待确认交接。"
        else:
            match = re.match(r"^(?:设置目标|确认目标|暂停目标|恢复目标|终止目标|确认终止目标|创建目标任务|申请完成目标|确认完成目标|确认目标直接证据|设置关联任务必要性|复查目标|申请启用目标复查|预览目标复查授权|停用目标复查) ([0-9a-fA-F]{8})", command)
            if match:
                goal = GoalStore(db, project.project_id if project else None).get(
                    user_ref, match[1].lower())
                if goal is None:
                    raise ValueError("Goal unavailable in current scope")
                target = f"Goal：{goal.title}（{goal.goal_id[:8]}；{goal.status}；修订 {goal.revision}）"
                if command.startswith("创建目标任务 "):
                    target += "；新任务默认为必要，未完成将阻断Goal完成。"
                if command.startswith("设置目标 ") and "完成计划" in command:
                    target += "；将要求重新确认目标与标准覆盖，无里程碑计划仍需直接确认证据及最终验收。"
                if command.startswith("设置关联任务必要性 "):
                    target += "；只调整必要性，专属/独立关系不变；须重新确认Goal及标准覆盖。"
                if command.startswith("确认目标直接证据 "):
                    target += f"；当前全部完成标准：{goal.success_criteria}；记录用户陈述，不等于工具独立核验或Goal完成。"
    return mode, scope, control_revision(db, user_ref), target
