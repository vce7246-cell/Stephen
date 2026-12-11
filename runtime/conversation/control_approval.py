"""One short-lived, session-bound approval for a natural control proposal."""

import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.cli.state import control_revision
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.database.repositories import transaction
from runtime.scope.store import ScopeStore
from runtime.router.approval_ttl import CLAUDE_TASK_APPROVAL_TTL


PLAN_APPROVAL_PREFIX = "计划审批:"
PLAN_EXECUTION_PREFIX = "执行已批准计划："


class ControlApproval:
    def __init__(self, db):
        self.db = db

    def pending(self, session_id, user_ref, command, expected_project_id):
        row = self.db.execute(
            "SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=? "
            "AND project_id IS ? AND status='pending'",
            (session_id, user_ref, expected_project_id)).fetchone()
        if row is None or datetime.now(timezone.utc) >= datetime.fromisoformat(row["expires_at"]):
            return None
        if row["command"] != command:
            # Short/full project IDs name the same operation, without changing
            # the exact original command that claim will eventually execute.
            references = [re.fullmatch(r"进入项目\s*([0-9a-fA-F-]+)", value)
                          for value in (row["command"], command)]
            if not all(references):
                return None
            projects = ScopeStore(self.db).projects(user_ref)
            targets = [{p.project_id for p in projects if p.status == "active"
                        and p.project_id.startswith(match[1])} for match in references]
            if len(targets[0]) != 1 or targets[0] != targets[1]:
                return None
        current = ScopeStore(self.db).current(user_ref)
        project_id = current.project_id if current else None
        if (project_id != expected_project_id
                or control_revision(self.db, user_ref) != row["state_revision"]):
            return None
        return row

    def preview(self, session_id, user_ref, command, expected_project_id, *, canonical=False, plan_label=None):
        if not self.db.execute("SELECT 1 FROM harness_sessions WHERE session_id=? "
                               "AND user_ref=?", (session_id, user_ref)).fetchone():
            return None
        code = uuid4().hex[:8]
        claude_task = command.startswith("执行ClaudeCode任务：")
        if command.startswith(PLAN_EXECUTION_PREFIX):
            try:
                proposal = json.loads(command[len(PLAN_EXECUTION_PREFIX):])
            except ValueError:
                return None
            claude_task = isinstance(proposal, dict) and str(proposal.get("executor_key")).endswith(":claude_code")
        ttl = CLAUDE_TASK_APPROVAL_TTL if claude_task else timedelta(minutes=10)
        expiry = (datetime.now(timezone.utc) + ttl).isoformat()
        with transaction(self.db):
            current = ScopeStore(self.db).current(user_ref)
            project_id = current.project_id if current else None
            if project_id != expected_project_id:
                return None
            goals = GoalStore(self.db, project_id)
            if plan_label is not None and project_id and command.startswith(PLAN_APPROVAL_PREFIX):
                label = plan_label
            elif canonical:
                # Explicit commands share the control impact description and this
                # session/version-bound claim; no command is executed by preview.
                from runtime.conversation.control_commands import preview_control
                try:
                    label = preview_control(self.db, user_ref, command)[-1] + "｜操作：" + command
                except ValueError:
                    return None
                review = re.fullmatch(r"确认目标复查授权 ([0-9a-f]{8})", command)
                if review:
                    code = review[1]
            elif command.startswith(("执行Codex任务：", "执行ClaudeCode任务：", PLAN_EXECUTION_PREFIX)):
                from runtime.router.task_execution import execution_label
                try:
                    label = execution_label(self.db, user_ref, command,
                                            'claude_code' if claude_task else 'codex')
                except (ValueError, OSError):
                    return None
            elif command == "进入个人模式":
                label = "个人模式"
            elif command.startswith("进入项目 "):
                short_id = command[len("进入项目 "):]
                candidates = [item for item in ScopeStore(self.db).projects(user_ref)
                              if item.status == "active" and item.project_id[:8] == short_id]
                if len(candidates) != 1:
                    return None
                label = f"项目 {candidates[0].name}（{short_id}）"
            elif command == "停用项目问答":
                if not current:
                    return None
                rows = self.db.execute(
                    "SELECT role,model_id,status FROM project_model_access "
                    "WHERE user_ref=? AND project_id=? AND status!='disabled' ORDER BY role",
                    (user_ref, project_id)).fetchall()
                if not rows:
                    return None
                label = (f"项目 {current.name}（{project_id[:8]}）｜拟停用项目问答授权：" +
                         "；".join(f"{row['role']} {row['model_id']}（{row['status']}）" for row in rows))
            elif command.startswith("创建目标："):
                title = command[len("创建目标："):].strip()
                if not 1 <= len(title) <= 80:
                    return None
                label = f"Goal 草稿：{title}（待补完成标准、期限和复查节奏）"
            elif command.startswith("设置目标 "):
                match = re.fullmatch(
                    r"设置目标 ([0-9a-f]{8}) (名称|完成标准|期限|复查节奏)[：:]\s*(.+)",
                    command)
                goal = goals.get(user_ref, match[1]) if match else None
                if (goal is None or goal.status in {"terminated", "completed"}
                        or goals.is_completed(goal.goal_id)):
                    return None
                field = {"名称": "title", "完成标准": "success_criteria",
                         "期限": "deadline_note", "复查节奏": "review_rhythm"}[match[2]]
                value = match[3].strip()
                if (not 1 <= len(value) <= (80 if field == "title" else 200)
                        or "\n" in value or GoalTaskStore._SENSITIVE.search(value)):
                    return None
                label = (f"Goal {goal.title}（{goal.goal_id[:8]}，修订 {goal.revision}）｜"
                         f"{match[2]}：{getattr(goal, field) or '未设置'} → {value}。"
                         "确认后成为新修订，旧复查授权与待核验证据失效；需重新确认 Goal。")
            elif command.startswith("创建目标任务 "):
                match = re.fullmatch(
                    r"创建目标任务 ([0-9a-f]{8})[：:]\s*(.+?)[；;]完成标准[：:]\s*(.+)",
                    command)
                goal = goals.get(user_ref, match[1]) if match else None
                if (goal is None or goal.status != "confirmed"
                        or goals.is_completed(goal.goal_id)
                        or not 1 <= len(match[2].strip()) <= 120
                        or not 1 <= len(match[3].strip()) <= 200
                        or GoalTaskStore._SENSITIVE.search(match[2] + match[3])):
                    return None
                label = (f"Goal {goal.title}（{goal.goal_id[:8]}）｜拟创建 Task："
                         f"{match[2].strip()}；完成标准：{match[3].strip()}。"
                         "确认后只创建待办 Task，不执行、不委派。")
            elif command.startswith("确认目标 "):
                goal = goals.get(user_ref, command.rsplit(" ", 1)[-1])
                if (goal is None or goal.status not in {"draft", "paused"}
                        or goals.is_completed(goal.goal_id)):
                    return None
                missing = [name for field, name in (("success_criteria", "完成标准"),
                           ("deadline_note", "期限"), ("review_rhythm", "复查节奏"))
                           if not getattr(goal, field)]
                if missing:
                    return None
                label = (f"Goal {goal.title}（{goal.goal_id[:8]}，{goal.status}）｜"
                         "已具备完成标准、期限与复查节奏；确认后不自动授权复查或通知。")
            elif command.startswith(("暂停目标 ", "恢复目标 ", "终止目标 ", "确认终止目标 ")):
                goal = goals.get(user_ref, command.rsplit(" ", 1)[-1])
                if goal is None:
                    return None
                if command.startswith('确认终止目标 '):
                    row=goals._row(user_ref,goal.goal_id[:8])
                    if (row['termination_requested_revision']!=goal.revision or not row['termination_requested_at'] or
                            datetime.now(timezone.utc)-datetime.fromisoformat(row['termination_requested_at'])>timedelta(minutes=10)):
                        return None
                impact = ('暂停后阻止新的专属推进与待发通知；原复查授权停用，历史证据保留。' if command.startswith('暂停目标 ') else
                          '只恢复人工跟进，重新核对期限、证据及授权；不自动恢复复查、通知或费用权限。' if command.startswith('恢复目标 ') else
                          '终止后停止专属推进与通知，保留历史，不能恢复；须通过原最终终止确认。')
                label = f"Goal {goal.title}（{goal.goal_id[:8]}，修订 {goal.revision}，{goal.status}）｜{impact}"
            elif command.startswith(("添加任务依赖 ", "移除任务依赖 ")):
                match = re.fullmatch(
                    r"(添加|移除)任务依赖 ([0-9a-f]{8}) ([0-9a-f]{8})", command)
                tasks = GoalTaskStore(self.db, goals)
                task = tasks.get(user_ref, match[2]) if match else None
                prerequisite = tasks.get(user_ref, match[3]) if match else None
                goal = goals.get(user_ref, task.goal_id[:8]) if task else None
                if (task is None or prerequisite is None or task.goal_id != prerequisite.goal_id
                        or task.status not in {"planned", "blocked"}
                        or goal is None or goal.status != "confirmed"
                        or goals.is_completed(goal.goal_id)):
                    return None
                label = (f"Task {task.title}（{task.task_id[:8]}）｜"
                         f"{match[1]}前置任务：{prerequisite.title}（{prerequisite.task_id[:8]}）。"
                         "确认后仅修改依赖，不开始任务。")
            elif command.startswith("阻塞目标任务 "):
                match = re.fullmatch(r"阻塞目标任务 ([0-9a-f]{8})[：:]\s*(.+)", command)
                if not match or not 1 <= len(match[2].strip()) <= 200 or (
                        GoalTaskStore._SENSITIVE.search(match[2])):
                    return None
                task = GoalTaskStore(self.db, goals).get(user_ref, match[1])
                goal = goals.get(user_ref, task.goal_id[:8]) if task else None
                if (task is None or task.status not in {"planned", "in_progress"}
                        or goal is None or goal.status != "confirmed"
                        or goals.is_completed(goal.goal_id)):
                    return None
                label = (f"Task {task.title}（{task.task_id[:8]}，{task.status}）｜"
                         f"拟标为受阻，用户原因：{match[2].strip()}")
            elif command.startswith("记录任务证据 "):
                match = re.fullmatch(
                    r"记录任务证据 ([0-9a-f]{8}) 用户确认[：:]\s*(.+)", command)
                if not match or not 1 <= len(match[2].strip()) <= 500 or (
                        GoalTaskStore._SENSITIVE.search(match[2])):
                    return None
                task_store = GoalTaskStore(self.db, goals)
                task = task_store.get(user_ref, match[1])
                goal = goals.get(user_ref, task.goal_id[:8]) if task else None
                if (task is None or goal is None or goal.status != "confirmed"
                        or goals.is_completed(goal.goal_id)
                        or (task.status not in {"in_progress", "blocked"} and not (
                            task.status == "completed" and
                            task_store.progress_status(user_ref, match[1]) == "needs_verification"))):
                    return None
                label = (f"Task {task.title}（{task.task_id[:8]}，{task.status}）｜"
                         f"拟记录用户陈述：{match[2].strip()}；尚未独立核验。")
            elif command.startswith("登记委派产物 "):
                match = re.fullmatch(r"登记委派产物 ([0-9a-f]{8})[：:]\s*(.+)", command)
                if not project_id or not match:
                    return None
                from runtime.router.service import AgentRouter
                handoff = AgentRouter(self.db).detail(user_ref, project_id, match[1])
                if not handoff or handoff["status"] != "needs_verification" or handoff["executor"] != "codex":
                    return None
                label = (f"交接 {match[1]}｜Task {handoff['task_title']}｜"
                         f"拟登记工作树相对文件：{match[2].strip()}；确认后仍须核对回执、Git 改动与文件，"
                         "文件作者、代码和测试另行核验")
            elif command.startswith(("核验委派产物 ", "撤回委派产物 ")):
                match = re.fullmatch(r"(核验|撤回)委派产物 ([0-9a-f]{8})[：:]\s*(.+)", command)
                if not project_id or not match or not 1 <= len(match[3].strip()) <= 500:
                    return None
                from runtime.router.artifacts import AgentArtifactStore
                artifact = AgentArtifactStore(self.db)._artifact(user_ref, project_id, match[2])
                if not artifact or artifact["status"] == "retracted" or (
                        match[1] == "核验" and artifact["status"] != "pending"):
                    return None
                label = (f"产物 {match[2]}｜交接 {artifact['handoff_id'][:8]}｜"
                         f"文件 {artifact['relative_path']}｜SHA-256 {artifact['sha256']}｜"
                         f"拟{'记录人工代码/测试核验' if match[1] == '核验' else '撤回'}：{match[3].strip()}；"
                         "确认后仍须独立确认 Task 证据")
            elif command.startswith("驳回委派回传 "):
                match = re.fullmatch(r"驳回委派回传 ([0-9a-f]{8})[：:]\s*(.+)", command)
                if not project_id or not match or not 1 <= len(match[2].strip()) <= 500 or (
                        GoalTaskStore._SENSITIVE.search(match[2])):
                    return None
                from runtime.router.service import AgentRouter
                handoff = AgentRouter(self.db).detail(user_ref, project_id, match[1])
                if not handoff or handoff["status"] != "needs_verification":
                    return None
                label = (f"交接 {match[1]}｜Task {handoff['task_title']}｜"
                         f"拟驳回，原因：{match[2].strip()}；确认后原 Task 不会自动完成")
            elif command.startswith(("开始目标任务 ", "完成目标任务 ", "取消目标任务 ")):
                task = GoalTaskStore(self.db, goals).get(
                    user_ref, command.rsplit(" ", 1)[-1])
                if task is None:
                    return None
                label = f"Task {task.title}（{task.task_id[:8]}，{task.status}）"
            else:
                return None
            revision = control_revision(self.db, user_ref)
            pending = self.pending(session_id, user_ref, command, project_id)
            if pending is not None:
                return pending["approval_code"], label
            self.db.execute(
                "INSERT INTO natural_control_approvals "
                "(session_id,user_ref,project_id,command,state_revision,approval_code,status,expires_at) "
                "VALUES (?,?,?,?,?,?,'pending',?) ON CONFLICT(session_id) DO UPDATE SET "
                "project_id=excluded.project_id,command=excluded.command,"
                "state_revision=excluded.state_revision,approval_code=excluded.approval_code,"
                "status='pending',expires_at=excluded.expires_at",
                (session_id, user_ref, project_id, command, revision, code, expiry))
        return code, label

    def cancel(self, session_id, user_ref):
        return self.db.execute("UPDATE natural_control_approvals SET status='expired' "
                               "WHERE session_id=? AND user_ref=? AND status='pending'",
                               (session_id,user_ref)).rowcount == 1

    def claim(self, session_id, user_ref, code=None, *, plan_command=None, execution_command=None):
        # Caller holds the write transaction through canonical execution.
        row = self.db.execute(
            "SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=? "
            "AND status='pending'", (session_id, user_ref)).fetchone()
        if row is None:
            return None, "当前会话没有待确认的操作。"
        current = ScopeStore(self.db).current(user_ref)
        project_id = current.project_id if current else None
        if row["command"].startswith(PLAN_APPROVAL_PREFIX):
            if plan_command != row["command"]:
                return None, "请使用本计划的 ID 和版本批准，通用确认不能批准计划。"
        elif plan_command is not None:
            return None, "当前没有匹配的待批准计划。"
        if row["command"].startswith((PLAN_EXECUTION_PREFIX, "执行ClaudeCode任务：")) and (
                code is None or execution_command != row["command"]):
            return None, "请用本会话的 /task confirm 和独立执行确认码。"
        if code is not None and code.lower() != row["approval_code"]:
            return None, "确认码不匹配；请核对本会话最近的待确认操作。"
        if (datetime.now(timezone.utc) >= datetime.fromisoformat(row["expires_at"])
                or project_id != row["project_id"]
                or control_revision(self.db, user_ref) != row["state_revision"]):
            self.db.execute("UPDATE natural_control_approvals SET status='expired' "
                            "WHERE session_id=?", (session_id,))
            return None, "模式、对象、授权或状态已变化，或确认已过期；请重新提出操作。"
        self.db.execute("UPDATE natural_control_approvals SET status='consumed' "
                        "WHERE session_id=?", (session_id,))
        return row["command"], None
