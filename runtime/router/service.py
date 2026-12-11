"""Single, human-mediated specialist handoff; no implicit external execution."""

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.database.repositories import transaction
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.memory.service import _SENSITIVE
from runtime.scope.store import ScopeStore
from runtime.router.approval_ttl import CLAUDE_TASK_APPROVAL_TTL


class AgentRouter:
    EXECUTORS = {"Codex": "codex", "ClaudeCode": "claude_code"}

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.scopes = ScopeStore(db)

    def _task(self, user_ref: str, project_id: str, task_short_id: str,
              *, allow_completed: bool = False):
        current = self.scopes.current(user_ref)
        if not current or current.project_id != project_id:
            return None
        goals = GoalStore(self.db, project_id)
        try:
            task = GoalTaskStore(self.db, goals)._task_row(user_ref, task_short_id)
        except ValueError:
            return None
        allowed = {"planned", "in_progress", "blocked"}
        if not task or task["status"] not in (allowed | {"completed"} if allow_completed else allowed):
            return None
        if not GoalTaskStore(self.db, goals).prerequisites_ready(user_ref, task["task_id"]):
            return None
        try:
            goal = goals._row(user_ref, task["goal_id"][:8])
        except ValueError:
            return None
        if (not goal or goal["status"] != "confirmed" or goals.is_completed(goal["goal_id"])):
            return None
        return task, goal, current

    def _handoff(self, user_ref: str, project_id: str, short_id: str):
        if not re.fullmatch(r"[0-9a-f]{8}", short_id):
            return None
        rows = self.db.execute(
            "SELECT * FROM agent_handoffs WHERE user_ref=? AND project_id=? "
            "AND substr(handoff_id,1,8)=?", (user_ref, project_id, short_id)).fetchall()
        return rows[0] if len(rows) == 1 else None

    def advise(self, user_ref: str, project_id: str, task_short_id: str) -> str | None:
        project = self.scopes.current(user_ref)
        if not project or project.project_id != project_id:
            return None
        goals = GoalStore(self.db, project_id)
        tasks = GoalTaskStore(self.db, goals)
        try:
            task = tasks.get(user_ref, task_short_id)
            goal = goals.get(user_ref, task.goal_id[:8]) if task else None
        except ValueError:
            return None
        if not task or not goal:
            return None
        label = f"项目 {project.name}｜Task {task.title}（{task.task_id[:8]}）｜"
        if goal.status != "confirmed":
            return label + "所属 Goal 未处于已确认状态；请先核对 Goal，暂不委派。"
        if task.status == "completed" and tasks.progress_status(user_ref, task_short_id) == "needs_verification":
            return (label + "Task 历史已完成，当前交接产物或证据待核验；先处理待核验交接。"
                    f"如需重做，发送 开始目标任务 {task.task_id[:8]}，再重新预览委派；不自动重试。")
        if task.status in {"completed", "cancelled"}:
            return label + f"Task 已{('完成' if task.status == 'completed' else '取消')}；无需再委派。"
        handoff = self.db.execute(
            "SELECT * FROM agent_handoffs WHERE task_id=? AND user_ref=? "
            "AND status IN ('pending','ready','needs_verification') "
            "ORDER BY created_at DESC LIMIT 1", (task.task_id, user_ref)).fetchone()
        if handoff and (handoff["goal_revision"] != goal.revision
                or handoff["goal_title"] != goal.title
                or handoff["goal_criteria"] != goal.success_criteria
                or handoff["goal_deadline"] != goal.deadline_note
                or handoff["task_title"] != task.title
                or handoff["task_criteria"] != task.success_criteria
                or (handoff["status"] != "needs_verification" and (
                    handoff["task_status"] != task.status or
                    handoff["task_updated_at"] != self.db.execute(
                        "SELECT updated_at FROM personal_goal_tasks WHERE task_id=?",
                        (task.task_id,)).fetchone()[0]))):
            return label + "交接依据已变化；旧交接不可执行或核验，请先取消并核对当前标准。"
        if handoff and handoff["status"] == "needs_verification":
            return label + "已有委派回传待核验；请先核对交付物和本 Task 证据，或驳回回传。"
        if project.sensitivity == "sensitive":
            return label + "当前项目标记敏感，只由用户在项目内推进；外部 Agent 委派不可用。"
        pending = [item for item in tasks.dependencies(user_ref, task_short_id)
                   if tasks.progress_status(user_ref, item.task_id[:8]) != "completed"]
        if pending:
            prerequisites = "、".join(f"{item.title}（{item.task_id[:8]}）" for item in pending)
            return label + f"前置任务未完成：{prerequisites}；先处理这些 Task，再预览委派。"
        if handoff and handoff["status"] == "ready":
            execution = self.db.execute(
                "SELECT status FROM codex_executions WHERE handoff_id=? AND user_ref=?",
                (handoff["handoff_id"], user_ref)).fetchone()
            if execution and execution["status"] == "returned":
                from runtime.router.codex_cli import git_change_status
                change = git_change_status(self.db, user_ref, project_id, handoff["handoff_id"])
                return (label + "Codex 已返回回执，交付待核验；"
                        + (change + "；" if change else "") + "请核对仓库改动、测试和证据。")
            if execution and execution["status"] in {"failed", "unknown"}:
                return label + "Codex 执行失败或效果未知；请核对后处理交接，不自动重试。"
            if execution and execution["status"] == "running":
                return label + "Codex 执行记录仍在处理中；请核对实际进程与结果，不重复启动。"
            return label + "已有待执行交接；请核对委派详情和回执，勿重复启动。" + self.unknown_execution_note(user_ref, project_id, task.task_id)
        if handoff and handoff["status"] == "pending":
            ttl = (CLAUDE_TASK_APPROVAL_TTL if handoff["executor"] == "claude_code"
                   else timedelta(minutes=10))
            if datetime.now(timezone.utc) - datetime.fromisoformat(
                    handoff["created_at"]) > ttl:
                return label + "交接预览已过期；请重新预览，不会沿用旧批准。"
            return label + "交接待用户确认；请核对预览。" + self.unknown_execution_note(user_ref, project_id, task.task_id)
        latest = self.db.execute(
            "SELECT h.handoff_id,h.status,x.status AS execution_status "
            "FROM agent_handoffs h LEFT JOIN codex_executions x ON x.handoff_id=h.handoff_id "
            "WHERE h.task_id=? AND h.user_ref=? ORDER BY h.created_at DESC,h.handoff_id DESC LIMIT 1",
            (task.task_id, user_ref)).fetchone()
        if latest and latest["status"] == "cancelled" and latest["execution_status"] == "unknown":
            return (label + f"上次取消的 Codex 执行结果未知（交接 {latest['handoff_id'][:8]}）；"
                    "先核对隔离工作树和可能的外部效果。历史记录保留，不自动重试；"
                    "如需再委派，须重新预览并确认。")
        return (label + f"完成标准：{task.success_criteria}。当前默认由用户推进；"
                "Codex 可在本机单次执行，但须先确认委派，再核对 Git 根目录并确认 CLI 执行预览；"
                "Claude Code 由用户手动转交。两者的交付结果均须单独核验。"
                + self.unknown_execution_note(user_ref, project_id, task.task_id))

    def unknown_execution_note(self, user_ref: str, project_id: str, task_id: str) -> str:
        row = self.db.execute(
            "SELECT h.handoff_id FROM agent_handoffs h JOIN codex_executions x "
            "ON x.handoff_id=h.handoff_id AND x.user_ref=h.user_ref "
            "WHERE h.user_ref=? AND h.project_id=? AND substr(h.task_id,1,8)=? "
            "AND h.status='cancelled' AND x.status='unknown' "
            "ORDER BY h.created_at DESC,h.handoff_id DESC LIMIT 1",
            (user_ref, project_id, task_id[:8])).fetchone()
        return (f"历史交接 {row['handoff_id'][:8]} 的 Codex 执行结果未知；"
                "请先核对隔离工作树和可能的外部效果，不自动重试。\n") if row else ""

    def preview(self, user_ref: str, project_id: str, task_short_id: str,
                executor: str):
        if executor not in self.EXECUTORS:
            return None
        with transaction(self.db):
            resolved = self._task(user_ref, project_id, task_short_id)
            if not resolved or resolved[2].sensitivity != "standard":
                return None
            task, goal, project = resolved
            fields = (project.name, goal["title"], goal["success_criteria"],
                      goal["deadline_note"], task["title"], task["success_criteria"])
            if any(not value or _SENSITIVE.search(value) for value in fields):
                return None
            active = self.db.execute(
                "SELECT status FROM agent_handoffs WHERE task_id=? "
                "AND status IN ('pending','ready','needs_verification')",
                (task["task_id"],)).fetchone()
            if active and active["status"] != "pending":
                return None
            self.db.execute("UPDATE agent_handoffs SET status='cancelled',approval_code=NULL "
                            "WHERE task_id=? AND status='pending'", (task["task_id"],))
            handoff_id, code = uuid4().hex, uuid4().hex[:8]
            while self.db.execute(
                    "SELECT 1 FROM agent_handoffs WHERE user_ref=? AND project_id=? "
                    "AND substr(handoff_id,1,8)=?", (user_ref, project_id, handoff_id[:8])).fetchone():
                handoff_id = uuid4().hex
            while self.db.execute(
                    "SELECT 1 FROM agent_handoffs WHERE user_ref=? AND approval_code=? "
                    "AND status='pending'", (user_ref, code)).fetchone():
                code = uuid4().hex[:8]
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute(
                """INSERT INTO agent_handoffs (
                handoff_id,user_ref,project_id,goal_id,goal_revision,task_id,task_updated_at,
                task_status,executor,status,approval_code,goal_title,goal_criteria,goal_deadline,
                task_title,task_criteria,return_summary,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (handoff_id, user_ref, project_id, goal["goal_id"], goal["revision"],
                 task["task_id"], task["updated_at"], task["status"],
                 self.EXECUTORS[executor], "pending",
                 code, goal["title"], goal["success_criteria"], goal["deadline_note"],
                 task["title"],
                 task["success_criteria"], None, now, now))
        return (handoff_id, code, project.name, goal["title"], goal["revision"],
                goal["success_criteria"], goal["deadline_note"],
                task["title"], task["success_criteria"])

    def confirm(self, user_ref: str, project_id: str, code: str):
        if not re.fullmatch(r"[0-9a-f]{8}", code):
            return None
        with transaction(self.db):
            row = self.db.execute(
                "SELECT * FROM agent_handoffs WHERE user_ref=? AND project_id=? "
                "AND approval_code=? AND status='pending'", (user_ref, project_id, code)).fetchone()
            ttl = (CLAUDE_TASK_APPROVAL_TTL if row and row["executor"] == "claude_code"
                   else timedelta(minutes=10))
            if not row or datetime.now(timezone.utc) - datetime.fromisoformat(
                    row["created_at"]) > ttl:
                return None
            resolved = self._task(user_ref, project_id, row["task_id"][:8])
            if not resolved or resolved[2].sensitivity != "standard":
                return None
            task, goal, project = resolved
            if (task["task_id"] != row["task_id"] or task["updated_at"] != row["task_updated_at"]
                    or task["status"] != row["task_status"]
                    or goal["revision"] != row["goal_revision"]
                    or goal["title"] != row["goal_title"]
                    or goal["success_criteria"] != row["goal_criteria"]
                    or goal["deadline_note"] != row["goal_deadline"]
                    or task["title"] != row["task_title"]
                    or task["success_criteria"] != row["task_criteria"]):
                return None
            self.db.execute("UPDATE agent_handoffs SET status='ready',approval_code=NULL, "
                            "updated_at=? WHERE handoff_id=?",
                            (datetime.now(timezone.utc).isoformat(), row["handoff_id"]))
        return self._package(row, project.name)

    def _package(self, row, project_name):
        warning = self.unknown_execution_note(row["user_ref"], row["project_id"], row["task_id"])
        return warning + (f"交接 {row['handoff_id'][:8]}｜由用户转交给 {row['executor']}；Stephen 尚未启动外部 Agent。\n"
                f"项目：{project_name}（{row['project_id'][:8]}）｜Goal：{row['goal_title']}（修订 {row['goal_revision']}）\n"
                f"Task：{row['task_title']}（{row['task_id'][:8]}）\n"
                f"完成标准：{row['task_criteria']}\nGoal 约束：{row['goal_criteria']}｜"
                f"期限：{row['goal_deadline']}\n"
                "停止条件：完成此 Task 的标准、遇到阻碍或超出上述范围时停止并回传。"
                "共享范围仅限上述字段；交付物需由用户核对后回传。")

    def ready_package(self, user_ref: str, project_id: str, short_id: str, executor: str = 'codex'):
        row = self._handoff(user_ref, project_id, short_id)
        resolved = self._task(user_ref, project_id, row["task_id"][:8]) if row else None
        if (not row or row["status"] != "ready" or row["executor"] != executor
                or not resolved or resolved[2].sensitivity != "standard"):
            return None
        task, goal, project = resolved
        if (task["task_id"] != row["task_id"] or task["updated_at"] != row["task_updated_at"]
                or task["status"] != row["task_status"]
                or goal["revision"] != row["goal_revision"]
                or goal["title"] != row["goal_title"]
                or goal["success_criteria"] != row["goal_criteria"]
                or goal["deadline_note"] != row["goal_deadline"]
                or task["title"] != row["task_title"]
                or task["success_criteria"] != row["task_criteria"]):
            return None
        return row["handoff_id"], self._package(row, project.name)
    def record_return(self, user_ref: str, project_id: str, short_id: str, summary: str) -> bool:
        if not 1 <= len(summary.strip()) <= 500 or _SENSITIVE.search(summary):
            return False
        with transaction(self.db):
            row = self._handoff(user_ref, project_id, short_id)
            resolved = self._task(user_ref, project_id, row["task_id"][:8]) if row else None
            if (not row or row["status"] != "ready" or not resolved
                    or resolved[0]["updated_at"] != row["task_updated_at"]
                    or resolved[0]["status"] != row["task_status"]
                    or resolved[1]["revision"] != row["goal_revision"]
                    or resolved[0]["title"] != row["task_title"]
                    or resolved[0]["success_criteria"] != row["task_criteria"]):
                return False
            latest_evidence = self.db.execute(
                "SELECT COALESCE(MAX(rowid),0) FROM goal_evidence WHERE task_id=?",
                (row["task_id"],)).fetchone()[0]
            self.db.execute("UPDATE agent_handoffs SET status='needs_verification', "
                            "return_summary=?,return_evidence_rowid=?,updated_at=? WHERE handoff_id=?",
                            (summary.strip(), latest_evidence,
                             datetime.now(timezone.utc).isoformat(), row["handoff_id"]))
        return True

    def review_return(self, user_ref: str, project_id: str, short_id: str,
                      accepted: bool, note: str, evidence_short_id: str | None = None) -> bool:
        note = note.strip()
        if not 1 <= len(note) <= 500 or _SENSITIVE.search(note):
            return False
        if accepted and (not evidence_short_id or not re.fullmatch(r"[0-9a-f]{8}", evidence_short_id)):
            return False
        with transaction(self.db):
            row = self._handoff(user_ref, project_id, short_id)
            resolved = self._task(user_ref, project_id, row["task_id"][:8],
                                  allow_completed=True) if row else None
            if (not row or row["status"] != "needs_verification" or not resolved
                    or resolved[0]["task_id"] != row["task_id"]
                    or (accepted and resolved[0]["status"] not in {"in_progress", "blocked"}
                        and not (resolved[0]["status"] == "completed" and
                                 GoalTaskStore(self.db, GoalStore(self.db, project_id)).progress_status(
                                     user_ref, row["task_id"][:8]) == "needs_verification"))
                    or resolved[0]["title"] != row["task_title"]
                    or resolved[0]["success_criteria"] != row["task_criteria"]
                    or resolved[1]["revision"] != row["goal_revision"]
                    or resolved[1]["title"] != row["goal_title"]
                    or resolved[1]["success_criteria"] != row["goal_criteria"]
                    or resolved[1]["deadline_note"] != row["goal_deadline"]):
                return False
            evidence_id = None
            if accepted:
                execution = self.db.execute(
                    "SELECT status FROM codex_executions WHERE handoff_id=? AND user_ref=?",
                    (row["handoff_id"], user_ref)).fetchone()
                if row["executor"] == "codex" and execution and execution["status"] == "returned":
                    from runtime.router.artifacts import AgentArtifactStore
                    if not AgentArtifactStore(self.db).checked_for_handoff(
                            user_ref, project_id, row["handoff_id"]):
                        return False
                rows = self.db.execute(
                    "SELECT rowid AS evidence_rowid,* FROM goal_evidence WHERE task_id=? AND user_ref=? "
                    "AND substr(evidence_id,1,8)=?",
                    (row["task_id"], user_ref, evidence_short_id)).fetchall()
                if (len(rows) != 1 or rows[0]["evidence_type"] != "user_confirmation"
                        or not rows[0]["valid"]
                        or rows[0]["evidence_rowid"] <= row["return_evidence_rowid"]):
                    return False
                evidence_id = rows[0]["evidence_id"]
            review_note = (row["verification_note"] + "｜重新审查：" + note
                           if row["verification_evidence_id"] and row["verification_note"] else note)
            self.db.execute(
                "UPDATE agent_handoffs SET status=?,"
                "verification_evidence_id=COALESCE(?,verification_evidence_id),"
                "verification_note=?,updated_at=? WHERE handoff_id=?",
                ("user_verified" if accepted else "rejected", evidence_id, review_note,
                 datetime.now(timezone.utc).isoformat(), row["handoff_id"]))
        return True

    def cancel(self, user_ref: str, project_id: str, short_id: str) -> bool:
        with transaction(self.db):
            row = self._handoff(user_ref, project_id, short_id)
            current = self.scopes.current(user_ref)
            if not row or row["status"] not in {"pending", "ready", "needs_verification"} or not current \
                    or current.project_id != project_id:
                return False
            self.db.execute("UPDATE agent_handoffs SET status='cancelled',approval_code=NULL, "
                            "updated_at=? WHERE handoff_id=?",
                            (datetime.now(timezone.utc).isoformat(), row["handoff_id"]))
        return True

    def detail(self, user_ref: str, project_id: str, short_id: str):
        if not self.scopes.current(user_ref) or self.scopes.current(user_ref).project_id != project_id:
            return None
        return self._handoff(user_ref, project_id, short_id)

