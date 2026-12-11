"""User-scoped Goal state and terminal lifecycle gates."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.database.repositories import transaction
from runtime.core.goal_deadlines import deadline_state


@dataclass(frozen=True)
class Goal:
    goal_id: str
    user_ref: str
    title: str
    success_criteria: str | None
    deadline_note: str | None
    review_rhythm: str | None
    status: str
    confirmed_at: str | None
    revision: int
    project_id: str | None
    updated_at: str
    completion_mode: str


class GoalStore:
    def __init__(self, db: sqlite3.Connection, project_id: str | None = None):
        self.db = db
        self.project_id = project_id

    def is_completed(self, goal_id: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM goal_completions WHERE goal_id=? AND confirmed_at IS NOT NULL",
            (goal_id,)).fetchone() is not None

    def _goal(self, row) -> Goal:
        values = [row[key] for key in (
            "goal_id", "user_ref", "title", "success_criteria", "deadline_note",
            "review_rhythm", "status", "confirmed_at", "revision", "project_id", "updated_at", "completion_mode")]
        if self.is_completed(row["goal_id"]):
            values[6] = "completed"
        return Goal(*values)

    def _row(self, user_ref: str, short_id: str):
        if len(short_id) != 8 or any(char not in "0123456789abcdef" for char in short_id):
            return None
        rows = self.db.execute(
            "SELECT * FROM personal_goals WHERE user_ref=? AND project_id IS ? AND substr(goal_id,1,8)=? "
            "AND (project_id IS NULL OR EXISTS (SELECT 1 FROM projects p "
            "WHERE p.project_id=personal_goals.project_id AND p.status='active'))",
            (user_ref, self.project_id, short_id)).fetchall()
        if len(rows) > 1:
            raise ValueError("ambiguous Goal ID")
        return rows[0] if rows else None

    def get(self, user_ref: str, short_id: str) -> Goal | None:
        row = self._row(user_ref, short_id)
        return self._goal(row) if row else None

    def list(self, user_ref: str) -> tuple[Goal, ...]:
        return tuple(self._goal(row) for row in self.db.execute(
            "SELECT * FROM personal_goals WHERE user_ref=? AND project_id IS ? "
            "AND (project_id IS NULL OR EXISTS (SELECT 1 FROM projects p "
            "WHERE p.project_id=personal_goals.project_id AND p.status='active')) "
            "ORDER BY updated_at DESC, goal_id",
            (user_ref, self.project_id)))

    def lifecycle(self, user_ref: str, short_id: str,
                  now: datetime | None = None) -> str | None:
        goal = self.get(user_ref, short_id)
        if not goal:
            return None
        if goal.status == "draft":
            return "pending_confirmation"
        if goal.status in {"paused", "completed", "terminated"}:
            return goal.status
        if deadline_state(goal.deadline_note, now or datetime.now(timezone.utc)) not in {"future", "unlimited"}:
            return "blocked"
        if self.db.execute(
                "SELECT 1 FROM goal_progress_evidence WHERE goal_id=? "
                "AND evidence_type='pending_verification' AND resolved_at IS NULL LIMIT 1",
                (goal.goal_id,)).fetchone():
            return "needs_verification"
        if goal.project_id is not None:
            return "active" if "手动" in (goal.review_rhythm or "") else "blocked"
        request = self.db.execute(
            "SELECT status FROM goal_schedule_requests WHERE goal_id=?", (goal.goal_id,)
        ).fetchone()
        if not request or request["status"] != "requested":
            return "active" if "手动" in (goal.review_rhythm or "") else "blocked"
        authorization = self.db.execute(
            "SELECT * FROM goal_review_authorizations WHERE goal_id=? AND user_ref=?",
            (goal.goal_id, user_ref)).fetchone()
        from runtime.database.repositories import Repository
        repository = Repository(self.db)
        instant = now or datetime.now(timezone.utc)
        if (not authorization or not repository.valid_goal_review(
                authorization["schedule_id"], authorization["grant_id"], goal.goal_id,
                instant)):
            return "blocked"
        from runtime.ai_research.grants import active_source_grants
        return "active" if active_source_grants(self.db, user_ref, instant) else "blocked"

    def create(self, user_ref: str, title: str) -> Goal:
        now = datetime.now(timezone.utc).isoformat()
        with transaction(self.db):
            if self.project_id is not None and not self.db.execute(
                    "SELECT 1 FROM projects WHERE project_id=? AND user_ref=? AND status='active'",
                    (self.project_id, user_ref)).fetchone():
                raise ValueError("inactive project")
            goal_id = uuid4().hex
            while self._row(user_ref, goal_id[:8]):
                goal_id = uuid4().hex
            self.db.execute(
                """INSERT INTO personal_goals
                (goal_id,user_ref,title,status,revision,created_at,updated_at,project_id)
                VALUES (?,?,?,'draft',1,?,?,?)""", (goal_id, user_ref, title, now, now, self.project_id))
        return self.get(user_ref, goal_id[:8])

    def _revoke_review_authorization(self, goal_id: str, stamp: str) -> None:
        authorization = self.db.execute(
            "SELECT * FROM goal_review_authorizations WHERE goal_id=? AND status='active'",
            (goal_id,)).fetchone()
        if authorization:
            self.db.execute("UPDATE schedules SET enabled=0,updated_at=? WHERE schedule_id=?",
                            (stamp, authorization["schedule_id"]))
            self.db.execute(
                "UPDATE automation_grants SET status='revoked',revoked_at=?,updated_at=? WHERE grant_id=?",
                (stamp, stamp, authorization["grant_id"]))
            self.db.execute(
                "UPDATE goal_review_authorizations SET status='revoked',updated_at=? WHERE goal_id=?",
                (stamp, goal_id))

    def _cancel_review_schedule_request(self, goal_id: str) -> None:
        stamp = datetime.now(timezone.utc).isoformat()
        self._revoke_review_authorization(goal_id, stamp)
        self.db.execute("UPDATE goal_review_approvals SET status='cancelled' "
                        "WHERE goal_id=? AND status='pending'", (goal_id,))
        self.db.execute(
            "UPDATE goal_schedule_requests SET status='disabled',updated_at=? "
            "WHERE goal_id=? AND status='requested'", (stamp, goal_id))

    def _sync_dedicated_reminders(self, goal_id: str, mode: str) -> None:
        now = datetime.now(timezone.utc)
        if mode == "resume":
            goal = self.db.execute("SELECT deadline_note FROM personal_goals WHERE goal_id=?", (goal_id,)).fetchone()
            if not goal or deadline_state(goal["deadline_note"], now) not in {"future", "unlimited"}:
                mode = "disable"
        stamp = now.isoformat()
        rows = self.db.execute(
            "SELECT t.task_id,t.user_id,t.grant_id,t.due_time,t.status,s.schedule_id "
            "FROM goal_personal_task_links l JOIN personal_tasks t ON t.task_id=l.task_id "
            "JOIN schedules s ON s.schedule_id='task:' || t.task_id "
            "WHERE l.goal_id=? AND l.relation='dedicated'", (goal_id,)).fetchall()
        for row in rows:
            if row["status"] != "pending":
                continue
            if mode == "cancel":
                self.db.execute("UPDATE personal_tasks SET status='cancelled' WHERE task_id=?",
                                (row["task_id"],))
            elif mode == "resume":
                from runtime.database.repositories import Repository
                if datetime.fromisoformat(row["due_time"]) <= now:
                    self.db.execute("UPDATE personal_tasks SET status='expired' WHERE task_id=?",
                                    (row["task_id"],))
                elif Repository(self.db).valid_grant(
                        row["grant_id"], "personal-task-reminder", now):
                    self.db.execute("UPDATE schedules SET enabled=1,updated_at=? WHERE schedule_id=?",
                                    (stamp, row["schedule_id"]))
                continue
            self.db.execute("UPDATE schedules SET enabled=0,updated_at=? WHERE schedule_id=?",
                            (stamp, row["schedule_id"]))

    def set_field(self, user_ref: str, short_id: str, field: str, value: str) -> Goal | None:
        if field not in {"title", "success_criteria", "deadline_note", "review_rhythm", "completion_mode"}:
            raise ValueError("invalid Goal field")
        if field == "completion_mode" and value not in {"milestones", "direct"}:
            raise ValueError("完成计划须为里程碑或无里程碑。")
        with transaction(self.db):
            row = self._row(user_ref, short_id)
            if not row or row["status"] == "terminated" or self.is_completed(row["goal_id"]):
                return None
            if field == "completion_mode" and value == "direct" and self.db.execute(
                    "SELECT 1 FROM goal_milestones WHERE goal_id=?", (row["goal_id"],)).fetchone():
                raise ValueError("已有里程碑不能以无里程碑计划绕过；请先核对现有计划。")
            self._revise_plan(row)
            self.db.execute(f"UPDATE personal_goals SET {field}=? WHERE goal_id=?",
                            (value, row["goal_id"]))
        return self.get(user_ref, short_id)

    def _revise_plan(self, row) -> None:
        """Called inside the caller's transaction for a user-requested plan change."""
        if row:
            status = "draft" if row["status"] == "confirmed" else row["status"]
            self._cancel_review_schedule_request(row["goal_id"])
            self._sync_dedicated_reminders(row["goal_id"], "disable")
            self.db.execute("UPDATE goal_progress_evidence SET valid=0, "
                            "resolved_at=CASE WHEN evidence_type='pending_verification' "
                            "THEN COALESCE(resolved_at,?) ELSE resolved_at END, "
                            "resolution_note=CASE WHEN evidence_type='pending_verification' "
                            "AND resolved_at IS NULL THEN '目标修订，旧结果失效' ELSE resolution_note END "
                            "WHERE goal_id=?",
                            (datetime.now(timezone.utc).isoformat(), row["goal_id"]))
            self.db.execute("UPDATE goal_milestones SET status='planned' "
                            "WHERE goal_id=? AND status='verified'", (row["goal_id"],))
            self.db.execute("DELETE FROM goal_completions WHERE goal_id=? AND confirmed_at IS NULL",
                            (row["goal_id"],))
            self.db.execute(
                """UPDATE personal_goals SET status=?, confirmed_at=NULL,
                revision=revision+1, termination_requested_revision=NULL,
                termination_requested_at=NULL, updated_at=? WHERE goal_id=? AND user_ref=?""",
                (status, datetime.now(timezone.utc).isoformat(), row["goal_id"], row["user_ref"]))

    def confirm(self, user_ref: str, short_id: str) -> tuple[Goal | None, str | None]:
        with transaction(self.db):
            row = self._row(user_ref, short_id)
            if not row or row["status"] == "terminated" or self.is_completed(row["goal_id"]):
                return None, "目标不存在、已完成或已终止。"
            if row["status"] == "confirmed" and row["confirmed_at"]:
                return self._goal(row), None
            missing = [label for field, label in (("success_criteria", "完成标准"),
                       ("deadline_note", "期限（可填无期限）"),
                       ("review_rhythm", "复查节奏（可填手动复查）")) if not row[field]]
            if missing:
                return None, "请先设置：" + "、".join(missing) + "。"
            now = datetime.now(timezone.utc).isoformat()
            status = "paused" if row["status"] == "paused" else "confirmed"
            self.db.execute(
                """UPDATE personal_goals SET status=?, confirmed_at=?, revision=revision+1,
                termination_requested_revision=NULL, termination_requested_at=NULL,
                updated_at=? WHERE goal_id=? AND user_ref=?""",
                (status, now, now, row["goal_id"], user_ref))
            if status == "confirmed":
                self._sync_dedicated_reminders(row["goal_id"], "resume")
        return self.get(user_ref, short_id), None

    def pause(self, user_ref: str, short_id: str) -> Goal | None:
        with transaction(self.db):
            row = self._row(user_ref, short_id)
            if not row or row["status"] not in {"confirmed", "paused"} or self.is_completed(row["goal_id"]):
                return None
            self._cancel_review_schedule_request(row["goal_id"])
            self._sync_dedicated_reminders(row["goal_id"], "disable")
            self.db.execute(
                """UPDATE personal_goals SET status='paused', revision=revision+1,
                termination_requested_revision=NULL, termination_requested_at=NULL,
                updated_at=? WHERE goal_id=? AND user_ref=?""",
                (datetime.now(timezone.utc).isoformat(), row["goal_id"], user_ref))
        return self.get(user_ref, short_id)

    def resume(self, user_ref: str, short_id: str) -> Goal | None:
        with transaction(self.db):
            row = self._row(user_ref, short_id)
            if (not row or row["status"] != "paused" or not row["confirmed_at"]
                    or self.is_completed(row["goal_id"])):
                return None
            stamp = datetime.now(timezone.utc).isoformat()
            if deadline_state(row["deadline_note"], datetime.fromisoformat(stamp)) not in {"future", "unlimited"}:
                self._cancel_review_schedule_request(row["goal_id"])
            self.db.execute(
                """UPDATE personal_goals SET status='confirmed', revision=revision+1,
                termination_requested_revision=NULL, termination_requested_at=NULL,
                updated_at=? WHERE goal_id=? AND user_ref=?""",
                (stamp, row["goal_id"], user_ref))
            self.db.execute(
                "UPDATE goal_progress_evidence SET valid=0,resolved_at=COALESCE(resolved_at,?),"
                "resolution_note=COALESCE(resolution_note,'目标恢复，旧修订证据须重新核验') "
                "WHERE goal_id=? AND user_ref=? AND valid=1 AND goal_revision<>?",
                (stamp, row["goal_id"], user_ref, row["revision"] + 1))
            self.db.execute(
                "UPDATE goal_milestones SET status='planned',updated_at=? "
                "WHERE goal_id=? AND user_ref=? AND status='verified'",
                (stamp, row["goal_id"], user_ref))
            self._sync_dedicated_reminders(row["goal_id"], "resume")
        return self.get(user_ref, short_id)

    def request_termination(self, user_ref: str, short_id: str) -> Goal | None:
        with transaction(self.db):
            row = self._row(user_ref, short_id)
            if not row or row["status"] == "terminated" or self.is_completed(row["goal_id"]):
                return None
            now = datetime.now(timezone.utc).isoformat()
            self.db.execute(
                """UPDATE personal_goals SET termination_requested_revision=?,
                termination_requested_at=? WHERE goal_id=? AND user_ref=?""",
                (row["revision"], now, row["goal_id"], user_ref))
        return self.get(user_ref, short_id)

    def terminate(self, user_ref: str, short_id: str) -> Goal | None:
        with transaction(self.db):
            row = self._row(user_ref, short_id)
            requested_at = row["termination_requested_at"] if row else None
            if (not row or row["status"] == "terminated" or self.is_completed(row["goal_id"]) or not requested_at
                    or row["termination_requested_revision"] != row["revision"]
                    or datetime.now(timezone.utc) - datetime.fromisoformat(requested_at)
                    > timedelta(minutes=10)):
                return None
            self._cancel_review_schedule_request(row["goal_id"])
            self._sync_dedicated_reminders(row["goal_id"], "cancel")
            self.db.execute(
                """UPDATE personal_goals SET status='terminated', revision=revision+1,
                termination_requested_revision=NULL, termination_requested_at=NULL,
                updated_at=? WHERE goal_id=? AND user_ref=?""",
                (datetime.now(timezone.utc).isoformat(), row["goal_id"], user_ref))
        return self.get(user_ref, short_id)





