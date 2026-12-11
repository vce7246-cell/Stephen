"""Goal-linked tasks and append-only, source-labelled evidence."""

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from uuid import uuid4

from runtime.database.repositories import Repository, transaction
from runtime.goals.store import GoalStore


@dataclass(frozen=True)
class GoalTask:
    task_id: str
    goal_id: str
    user_ref: str
    title: str
    success_criteria: str
    status: str
    block_reason: str | None
    updated_at: str
    necessity: str


@dataclass(frozen=True)
class GoalEvidence:
    evidence_id: str
    task_id: str
    user_ref: str
    evidence_type: str
    summary: str
    recorded_at: str
    valid: int
    invalidated_at: str | None
    invalid_reason: str | None


class GoalTaskStore:
    _SENSITIVE = re.compile(r"(?i)(https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}|token|password|secret|api.?key|密钥|密码|验证码|身份证|银行卡|护照)")
    def __init__(self, db: sqlite3.Connection, goals: GoalStore | None = None):
        self.db = db
        self.goals = goals or GoalStore(db)

    @staticmethod
    def _task(row) -> GoalTask:
        return GoalTask(*(row[key] for key in (
            "task_id", "goal_id", "user_ref", "title", "success_criteria",
            "status", "block_reason", "updated_at", "necessity")))

    @staticmethod
    def _evidence(row) -> GoalEvidence:
        return GoalEvidence(*(row[key] for key in (
            "evidence_id", "task_id", "user_ref", "evidence_type", "summary", "recorded_at",
            "valid", "invalidated_at", "invalid_reason")))

    def _task_row(self, user_ref: str, short_id: str):
        if len(short_id) != 8 or any(char not in "0123456789abcdef" for char in short_id):
            return None
        rows = self.db.execute(
            "SELECT t.* FROM personal_goal_tasks t JOIN personal_goals g ON g.goal_id=t.goal_id "
            "WHERE t.user_ref=? AND g.user_ref=? AND g.project_id IS ? "
            "AND substr(t.task_id,1,8)=?",
            (user_ref, user_ref, self.goals.project_id, short_id)).fetchall()
        if len(rows) > 1:
            raise ValueError("ambiguous Task ID")
        return rows[0] if rows else None

    def create(self, user_ref: str, goal_short_id: str, title: str,
               success_criteria: str) -> GoalTask | None:
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            if not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"]):
                return None
            task_id = uuid4().hex
            while self.db.execute(
                    "SELECT 1 FROM personal_goal_tasks WHERE user_ref=? AND substr(task_id,1,8)=?",
                    (user_ref, task_id[:8])).fetchone():
                task_id = uuid4().hex
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute(
                """INSERT INTO personal_goal_tasks
                (task_id,goal_id,user_ref,title,success_criteria,status,created_at,updated_at,necessity)
                VALUES (?,?,?,?,?,'planned',?,?,'required')""",
                (task_id, goal["goal_id"], user_ref, title, success_criteria, now, now))
        return self.get(user_ref, task_id[:8])

    def set_necessity(self, user_ref: str, short_id: str, necessity: str) -> bool:
        if necessity not in {"required", "reference"}:
            raise ValueError("任务必要性须为必要或参考。")
        with transaction(self.db):
            task = self._task_row(user_ref, short_id)
            goal = self.goals._row(user_ref, task["goal_id"][:8]) if task else None
            if not goal or goal["status"] == "terminated" or self.goals.is_completed(goal["goal_id"]):
                return False
            if task["necessity"] == necessity:
                return True
            self.goals._revise_plan(goal)
            self.db.execute("UPDATE personal_goal_tasks SET necessity=?,updated_at=? WHERE task_id=?",
                            (necessity, datetime.now(timezone.utc).isoformat(), task["task_id"]))
        return True

    def list_for_goal(self, user_ref: str, goal_short_id: str) -> tuple[GoalTask, ...] | None:
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return None
        return tuple(self._task(row) for row in self.db.execute(
            """SELECT * FROM personal_goal_tasks WHERE user_ref=? AND goal_id=?
            ORDER BY created_at, task_id""", (user_ref, goal["goal_id"])))

    def get(self, user_ref: str, short_id: str) -> GoalTask | None:
        row = self._task_row(user_ref, short_id)
        return self._task(row) if row else None

    def progress_status(self, user_ref: str, task_short_id: str) -> str | None:
        task = self._task_row(user_ref, task_short_id)
        if not task:
            return None
        if task["status"] == "completed":
            if self._invalid_accepted_artifacts(user_ref, task):
                return "needs_verification"
            if self.db.execute(
                    "SELECT 1 FROM agent_handoffs WHERE task_id=? AND user_ref=? "
                    "AND status='needs_verification' LIMIT 1",
                    (task["task_id"], user_ref)).fetchone():
                return "needs_verification"
            if not self.db.execute(
                    "SELECT 1 FROM goal_evidence WHERE task_id=? AND user_ref=? AND valid=1",
                    (task["task_id"], user_ref)).fetchone():
                return "needs_verification"
            return "completed"
        if task["status"] == "cancelled":
            return "cancelled"
        awaiting = self.db.execute(
            "SELECT 1 FROM agent_handoffs h LEFT JOIN codex_executions x "
            "ON x.handoff_id=h.handoff_id AND x.user_ref=h.user_ref "
            "WHERE h.task_id=? AND h.user_ref=? AND "
            "(h.status='needs_verification' OR "
            "(h.status='ready' AND x.status IN ('returned','unknown'))) LIMIT 1",
            (task["task_id"], user_ref)).fetchone()
        if awaiting:
            return "needs_verification"
        failed = self.db.execute(
            "SELECT 1 FROM agent_handoffs h JOIN codex_executions x "
            "ON x.handoff_id=h.handoff_id AND x.user_ref=h.user_ref "
            "WHERE h.task_id=? AND h.user_ref=? AND h.status='ready' "
            "AND x.status='failed' LIMIT 1",
            (task["task_id"], user_ref)).fetchone()
        return "blocked" if failed else task["status"]

    def _invalid_accepted_artifacts(self, user_ref, task):
        if self.goals.project_id is None:
            return False
        from runtime.router.artifacts import AgentArtifactStore
        return AgentArtifactStore(self.db).invalid_accepted_for_task(
            user_ref, self.goals.project_id, task["task_id"])

    def prerequisites_ready(self, user_ref, task_id):
        task = self._task_row(user_ref, task_id[:8])
        if not task or task["task_id"] != task_id:
            return False
        rows = self.db.execute(
            "WITH RECURSIVE ancestors(task_id) AS ("
            "SELECT prerequisite_id FROM goal_task_dependencies WHERE task_id=? "
            "UNION SELECT d.prerequisite_id FROM goal_task_dependencies d "
            "JOIN ancestors a ON d.task_id=a.task_id) "
            "SELECT a.task_id,t.user_ref,t.goal_id FROM ancestors a "
            "LEFT JOIN personal_goal_tasks t ON t.task_id=a.task_id", (task_id,)).fetchall()
        return all(row["task_id"] != task_id and row["user_ref"] == user_ref
                   and row["goal_id"] == task["goal_id"]
                   and self.progress_status(user_ref, row["task_id"][:8]) == "completed"
                   for row in rows)

    def evidence(self, user_ref: str, task_short_id: str) -> tuple[GoalEvidence, ...] | None:
        task = self._task_row(user_ref, task_short_id)
        if not task:
            return None
        return tuple(self._evidence(row) for row in self.db.execute(
            """SELECT * FROM goal_evidence WHERE user_ref=? AND task_id=?
            ORDER BY recorded_at, evidence_id""", (user_ref, task["task_id"])))

    def dependencies(self, user_ref: str, task_short_id: str) -> tuple[GoalTask, ...] | None:
        task = self._task_row(user_ref, task_short_id)
        if not task:
            return None
        return tuple(self._task(row) for row in self.db.execute(
            "SELECT p.* FROM goal_task_dependencies d "
            "JOIN personal_goal_tasks p ON p.task_id=d.prerequisite_id "
            "WHERE d.task_id=? ORDER BY p.created_at,p.task_id", (task["task_id"],)))

    def add_dependency(self, user_ref: str, task_short_id: str,
                       prerequisite_short_id: str) -> bool:
        with transaction(self.db):
            task = self._task_row(user_ref, task_short_id)
            prerequisite = self._task_row(user_ref, prerequisite_short_id)
            if (not task or not prerequisite or task["task_id"] == prerequisite["task_id"]
                    or task["goal_id"] != prerequisite["goal_id"]
                    or task["status"] not in {"planned", "blocked"}
                    or prerequisite["status"] == "cancelled"):
                return False
            goal = self.goals._row(user_ref, task["goal_id"][:8])
            if not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"]):
                return False
            cycle = self.db.execute(
                "WITH RECURSIVE ancestors(task_id) AS ("
                "SELECT prerequisite_id FROM goal_task_dependencies WHERE task_id=? "
                "UNION SELECT d.prerequisite_id FROM goal_task_dependencies d "
                "JOIN ancestors a ON d.task_id=a.task_id) "
                "SELECT 1 FROM ancestors WHERE task_id=? LIMIT 1",
                (prerequisite["task_id"], task["task_id"])).fetchone()
            if cycle or self.db.execute(
                    "SELECT 1 FROM goal_task_dependencies WHERE task_id=? AND prerequisite_id=?",
                    (task["task_id"], prerequisite["task_id"])).fetchone():
                return False
            self.db.execute("INSERT INTO goal_task_dependencies VALUES (?,?)",
                            (task["task_id"], prerequisite["task_id"]))
            self.db.execute("UPDATE personal_goal_tasks SET updated_at=? WHERE task_id=?",
                            (datetime.now(timezone.utc).isoformat(), task["task_id"]))
        return True

    def remove_dependency(self, user_ref: str, task_short_id: str,
                          prerequisite_short_id: str) -> bool:
        with transaction(self.db):
            task = self._task_row(user_ref, task_short_id)
            prerequisite = self._task_row(user_ref, prerequisite_short_id)
            if (not task or not prerequisite or task["goal_id"] != prerequisite["goal_id"]
                    or task["status"] not in {"planned", "blocked"}):
                return False
            goal = self.goals._row(user_ref, task["goal_id"][:8])
            if not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"]):
                return False
            changed = self.db.execute(
                "DELETE FROM goal_task_dependencies WHERE task_id=? AND prerequisite_id=?",
                (task["task_id"], prerequisite["task_id"]))
            if changed.rowcount:
                self.db.execute("UPDATE personal_goal_tasks SET updated_at=? WHERE task_id=?",
                                (datetime.now(timezone.utc).isoformat(), task["task_id"]))
        return changed.rowcount == 1

    def start(self, user_ref: str, task_short_id: str) -> GoalTask | None:
        return self._transition(user_ref, task_short_id, {"planned", "blocked", "completed"},
                                "in_progress", None)

    def block(self, user_ref: str, task_short_id: str, reason: str) -> GoalTask | None:
        return self._transition(user_ref, task_short_id, {"planned", "in_progress"},
                                "blocked", reason)

    def cancel(self, user_ref: str, task_short_id: str) -> GoalTask | None:
        return self._transition(user_ref, task_short_id,
                                {"planned", "in_progress", "blocked"}, "cancelled", None)

    def _transition(self, user_ref: str, short_id: str, allowed: set[str],
                    status: str, reason: str | None) -> GoalTask | None:
        with transaction(self.db):
            row = self._task_row(user_ref, short_id)
            if not row or row["status"] not in allowed:
                return None
            if row["status"] == "completed" and (status != "in_progress" or
                    self.progress_status(user_ref, short_id) != "needs_verification"):
                return None
            goal = self.db.execute(
                "SELECT goal_id,status FROM personal_goals WHERE user_ref=? AND goal_id=?",
                (user_ref, row["goal_id"])).fetchone()
            if not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"]):
                return None
            if status == "in_progress" and not self.prerequisites_ready(user_ref, row["task_id"]):
                return None
            self.db.execute(
                """UPDATE personal_goal_tasks SET status=?, block_reason=?, updated_at=?
                WHERE task_id=? AND user_ref=?""",
                (status, reason, datetime.now(timezone.utc).isoformat(), row["task_id"], user_ref))
        return self.get(user_ref, short_id)

    def add_user_evidence(self, user_ref: str, task_short_id: str,
                          summary: str) -> GoalEvidence | None:
        if not 1 <= len(summary.strip()) <= 500 or self._SENSITIVE.search(summary):
            return None
        with transaction(self.db):
            task = self._task_row(user_ref, task_short_id)
            if not task or (task["status"] not in {"in_progress", "blocked"}
                    and not (task["status"] == "completed" and
                             self.progress_status(user_ref, task_short_id) == "needs_verification")):
                return None
            goal = self.db.execute(
                "SELECT goal_id,status FROM personal_goals WHERE user_ref=? AND goal_id=?",
                (user_ref, task["goal_id"])).fetchone()
            if not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"]):
                return None
            evidence_id = uuid4().hex
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute(
                """INSERT INTO goal_evidence
                (evidence_id,task_id,user_ref,evidence_type,summary,recorded_at)
                VALUES (?,?,?,'user_confirmation',?,?)""",
                (evidence_id, task["task_id"], user_ref, summary.strip(), now))
            self.db.execute("UPDATE personal_goal_tasks SET updated_at=? WHERE task_id=?",
                            (now, task["task_id"]))
        rows = self.db.execute("SELECT * FROM goal_evidence WHERE evidence_id=?", (evidence_id,))
        return self._evidence(rows.fetchone())

    def invalidate_evidence(self, user_ref: str, evidence_short_id: str, reason: str) -> bool:
        if (not re.fullmatch(r"[0-9a-f]{8}", evidence_short_id)
                or not 1 <= len(reason.strip()) <= 200 or self._SENSITIVE.search(reason)):
            return False
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT e.*,g.goal_id,t.necessity FROM goal_evidence e JOIN personal_goal_tasks t ON t.task_id=e.task_id "
                "JOIN personal_goals g ON g.goal_id=t.goal_id AND g.user_ref=t.user_ref "
                "WHERE e.user_ref=? AND substr(e.evidence_id,1,8)=? AND e.valid=1 "
                "AND g.project_id IS ? AND g.status='confirmed' "
                "AND t.status IN ('in_progress','blocked','completed')",
                (user_ref, evidence_short_id, self.goals.project_id)).fetchall()
            if len(rows) != 1 or self.goals.is_completed(rows[0]["goal_id"]):
                return False
            row = rows[0]
            stamp = datetime.now(timezone.utc).isoformat()
            self.db.execute("UPDATE goal_evidence SET valid=0,invalidated_at=?,invalid_reason=? "
                            "WHERE evidence_id=?", (stamp, reason.strip(), row["evidence_id"]))
            self.db.execute("UPDATE personal_goal_tasks SET updated_at=? WHERE task_id=?",
                            (stamp, row["task_id"]))
            if row["necessity"] == "required":
                self.db.execute(
                    "UPDATE goal_milestones SET status='planned',updated_at=? WHERE milestone_id IN "
                    "(SELECT milestone_id FROM goal_task_milestones WHERE task_id=?) AND status='verified'",
                    (stamp, row["task_id"]))
                self.db.execute(
                    "UPDATE goal_progress_evidence SET valid=0,resolved_at=?,resolution_note=? WHERE goal_id=? AND valid=1 "
                    "AND evidence_type='user_confirmation' AND (milestone_id IS NULL OR milestone_id IN "
                    "(SELECT milestone_id FROM goal_task_milestones WHERE task_id=?))",
                    (stamp, "必要任务证据失效：" + reason.strip(), row["goal_id"], row["task_id"]))
            self.db.execute("DELETE FROM goal_completions WHERE goal_id=? AND confirmed_at IS NULL",
                            (row["goal_id"],))
            self.db.execute(
                "UPDATE agent_handoffs SET status='needs_verification',updated_at=? "
                "WHERE user_ref=? AND task_id=? AND status='user_verified' "
                "AND verification_evidence_id=?",
                (stamp, user_ref, row["task_id"], row["evidence_id"]))
            from runtime.goals.progress import GoalProgressStore
            GoalProgressStore(self.db, self.goals)._refresh_references(
                self.goals._row(user_ref, row["goal_id"][:8]))
        return True

    def disputes_for_task(self, user_ref: str, task_short_id: str):
        task = self._task_row(user_ref, task_short_id)
        if not task:
            return None
        return tuple(self.db.execute(
            "SELECT * FROM task_evidence_disputes WHERE user_ref=? AND task_id=? "
            "ORDER BY reported_at,dispute_id", (user_ref, task["task_id"])))

    def report_completed_dispute(self, user_ref: str, evidence_short_id: str,
                                 reason: str) -> str | None:
        if (not re.fullmatch(r"[0-9a-f]{8}", evidence_short_id)
                or not 1 <= len(reason.strip()) <= 200 or self._SENSITIVE.search(reason)):
            return None
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT e.evidence_id,e.task_id,t.goal_id FROM goal_evidence e "
                "JOIN personal_goal_tasks t ON t.task_id=e.task_id AND t.user_ref=e.user_ref "
                "JOIN personal_goals g ON g.goal_id=t.goal_id AND g.user_ref=t.user_ref "
                "JOIN goal_completions c ON c.goal_id=g.goal_id AND c.confirmed_at IS NOT NULL "
                "WHERE e.user_ref=? AND substr(e.evidence_id,1,8)=? AND e.valid=1 "
                "AND t.status='completed' AND g.project_id IS ?",
                (user_ref, evidence_short_id, self.goals.project_id)).fetchall()
            if len(rows) != 1 or self.db.execute(
                    "SELECT 1 FROM task_evidence_disputes WHERE evidence_id=? AND status='open'",
                    (rows[0]["evidence_id"],)).fetchone():
                return None
            dispute_id = uuid4().hex
            self.db.execute(
                "INSERT INTO task_evidence_disputes "
                "(dispute_id,goal_id,task_id,evidence_id,user_ref,reason,status,reported_at) "
                "VALUES (?,?,?,?,?,?,'open',?)",
                (dispute_id, rows[0]["goal_id"], rows[0]["task_id"],
                 rows[0]["evidence_id"], user_ref, reason.strip(),
                 datetime.now(timezone.utc).isoformat()))
        return dispute_id

    def resolve_completed_dispute(self, user_ref: str, dispute_short_id: str,
                                  note: str) -> bool:
        if (not re.fullmatch(r"[0-9a-f]{8}", dispute_short_id)
                or not 1 <= len(note.strip()) <= 200 or self._SENSITIVE.search(note)):
            return False
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT d.dispute_id FROM task_evidence_disputes d "
                "JOIN personal_goals g ON g.goal_id=d.goal_id AND g.user_ref=d.user_ref "
                "WHERE d.user_ref=? AND substr(d.dispute_id,1,8)=? "
                "AND d.status='open' AND g.project_id IS ?",
                (user_ref, dispute_short_id, self.goals.project_id)).fetchall()
            if len(rows) != 1:
                return False
            self.db.execute(
                "UPDATE task_evidence_disputes SET status='user_resolved',resolved_at=?, "
                "resolution_note=? WHERE dispute_id=? AND status='open'",
                (datetime.now(timezone.utc).isoformat(), note.strip(), rows[0]["dispute_id"]))
        return True

    def complete(self, user_ref: str, task_short_id: str) -> tuple[GoalTask | None, str | None]:
        with transaction(self.db):
            task = self._task_row(user_ref, task_short_id)
            if not task or task["status"] not in {"in_progress", "blocked"}:
                return None, "仅进行中或受阻的任务可完成。"
            goal = self.db.execute(
                "SELECT goal_id,status FROM personal_goals WHERE user_ref=? AND goal_id=?",
                (user_ref, task["goal_id"])).fetchone()
            if not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"]):
                return None, "目标未确认、已暂停或已终止；不能更新任务进展。"
            if self.db.execute(
                    "SELECT 1 FROM agent_handoffs WHERE task_id=? "
                    "AND status IN ('ready','needs_verification') LIMIT 1",
                    (task["task_id"],)).fetchone():
                return None, "委派回传尚未核验；请先核对交付物并处理交接，或取消交接。"
            if self._invalid_accepted_artifacts(user_ref, task):
                return None, "已核验的委派产物已撤回或变化；请先重新核对交付物。"
            if not self.db.execute(
                    "SELECT 1 FROM goal_evidence WHERE user_ref=? AND task_id=? AND valid=1 LIMIT 1",
                    (user_ref, task["task_id"])).fetchone():
                return None, "完成任务前，请先记录一条用户确认或可核验结果作为证据。"
            now = datetime.now(timezone.utc)
            self.db.execute(
                """UPDATE personal_goal_tasks SET status='completed', block_reason=NULL,
                updated_at=? WHERE task_id=? AND user_ref=?""",
                (now.isoformat(), task["task_id"], user_ref))
            authorization = self.db.execute(
                "SELECT * FROM goal_review_authorizations WHERE goal_id=? AND user_ref=? "
                "AND status='active'", (goal["goal_id"], user_ref)).fetchone()
            if authorization and Repository(self.db).valid_goal_review(
                    authorization["schedule_id"], authorization["grant_id"],
                    goal["goal_id"], now):
                schedule = self.db.execute("SELECT timezone FROM schedules WHERE schedule_id=?",
                                           (authorization["schedule_id"],)).fetchone()
                logical_date = now.astimezone(ZoneInfo(schedule["timezone"])).date().isoformat()
                self.db.execute(
                    """INSERT OR IGNORE INTO event_inbox
                    (event_id,event_type,source,schedule_id,source_event_ref,subject_ref,
                     deduplication_key,occurred_at,received_at,payload_ref,
                     data_classification,processing_status)
                    VALUES (?,'goal.task.completed','goal-task',?,?,?,?,?,?,?,?,'pending')""",
                    (uuid4().hex, authorization["schedule_id"], task["task_id"],
                     goal["goal_id"], f"{task['task_id']}:{goal['goal_id']}",
                     now.isoformat(), now.isoformat(), logical_date, "sensitive"))
        return self.get(user_ref, task_short_id), None








