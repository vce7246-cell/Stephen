"""Persistent tasks; creation stores a one-shot schedule for the Scheduler."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.core.clock import utc_text
from runtime.database.repositories import Repository, transaction


WORKFLOW_ID = "personal-task-reminder"
WORKFLOW_VERSION = "1"
CAPABILITY = "task-manage"


def grant_active(repository: Repository, grant_id: str, user_id: str,
                 now: datetime) -> bool:
    grant = repository.one("automation_grants", "grant_id", grant_id)
    if (grant is None or grant["user_ref"] != user_id
            or not repository.valid_grant(grant_id, WORKFLOW_ID, now)):
        return False
    try:
        return (json.loads(grant["scope_json"]) ==
                {"version": 1, "capabilities": [CAPABILITY]}
                and json.loads(grant["notification_scope_json"]) ==
                {"version": 1, "channels": ["wecom"]})
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True)
class PersonalTask:
    task_id: str
    user_id: str
    title: str
    description: str | None
    due_time: str
    status: str
    created_at: str
    completed_at: str | None
    source: str
    grant_id: str
    archived_at: str | None


class TaskStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    @staticmethod
    def _task(row):
        return PersonalTask(**dict(row)) if row else None

    def get(self, user_id: str, task_id: str) -> PersonalTask | None:
        return self._task(self.db.execute(
            "SELECT * FROM personal_tasks WHERE user_id=? AND task_id=?",
            (user_id, task_id)).fetchone())

    def list_pending(self, user_id: str) -> tuple[PersonalTask, ...]:
        return tuple(self._task(row) for row in self.db.execute(
            """SELECT * FROM personal_tasks WHERE user_id=? AND status='pending'
               AND archived_at IS NULL
               ORDER BY due_time, task_id LIMIT 50""", (user_id,)))

    def reconcile(self, user_id: str, now: datetime) -> None:
        """Move due tasks to expired and archive them after the retention window."""
        stamp = utc_text(now)
        cutoff = utc_text(now - timedelta(days=7))
        with transaction(self.db):
            self.db.execute("""UPDATE personal_tasks SET status='expired'
                WHERE user_id=? AND status='pending' AND due_time<=?
                AND archived_at IS NULL""", (user_id, stamp))
            self.db.execute("""UPDATE personal_tasks SET archived_at=?
                WHERE user_id=? AND status='expired' AND due_time<=?
                AND archived_at IS NULL""", (stamp, user_id, cutoff))
            self.db.execute("""UPDATE schedules SET enabled=0,updated_at=?
                WHERE enabled=1 AND schedule_id IN (SELECT 'task:' || task_id FROM personal_tasks
                WHERE user_id=? AND status='expired')""", (stamp, user_id))

    def list_open(self, user_id: str, now: datetime) -> tuple[PersonalTask, ...]:
        self.reconcile(user_id, now)
        return tuple(self._task(row) for row in self.db.execute(
            """SELECT * FROM personal_tasks
               WHERE user_id=? AND status IN ('pending','expired')
               AND archived_at IS NULL ORDER BY due_time, task_id LIMIT 50""",
            (user_id,)))

    def create(self, user_id: str, grant_id: str, title: str, due: datetime,
               timezone_name: str, now: datetime, description: str | None = None
               ) -> tuple[PersonalTask, bool]:
        if (not user_id or not grant_id or not 1 <= len(title.strip()) <= 120
                or due.tzinfo is None or now.tzinfo is None or due <= now
                or description is not None and len(description) > 500):
            raise ValueError("invalid task")
        due_utc = utc_text(due)
        stamp = utc_text(now)
        title = title.strip()
        with transaction(self.db):
            existing = self.db.execute(
                """SELECT * FROM personal_tasks WHERE user_id=? AND title=?
                   AND due_time=? AND status='pending'""",
                (user_id, title, due_utc)).fetchone()
            if existing:
                return self._task(existing), False
            task_id = str(uuid4())
            self.db.execute("""INSERT INTO personal_tasks
                (task_id,user_id,title,description,due_time,status,created_at,
                 completed_at,source,grant_id)
                VALUES (?,?,?,?,?,'pending',?,NULL,'user_explicit',?)""",
                (task_id, user_id, title, description, due_utc, stamp, grant_id))
            self.db.execute("""INSERT INTO schedules
                (schedule_id,workflow_id,workflow_version,automation_grant_id,
                 expression,timezone,enabled,next_run_at,misfire_policy,
                 concurrency_policy,created_at,updated_at)
                VALUES (?,?,?,?,'once',?,1,?,'run-once','forbid-overlap',?,?)""",
                (f"task:{task_id}", WORKFLOW_ID, WORKFLOW_VERSION, grant_id,
                 timezone_name, due_utc, stamp, stamp))
            return self.get(user_id, task_id), True

    def resolve_open(self, user_id: str, title_or_id: str,
                     now: datetime) -> tuple[PersonalTask, ...]:
        if not title_or_id:
            return self.list_open(user_id, now)
        self.reconcile(user_id, now)
        return tuple(self._task(row) for row in self.db.execute(
            """SELECT * FROM personal_tasks WHERE user_id=?
               AND status IN ('pending','expired') AND archived_at IS NULL
               AND (task_id=? OR title=?) ORDER BY due_time, task_id LIMIT 50""",
            (user_id, title_or_id, title_or_id)))

    def resolve_pending(self, user_id: str, title_or_id: str) -> tuple[PersonalTask, ...]:
        if not title_or_id:
            return self.list_pending(user_id)
        return tuple(self._task(row) for row in self.db.execute(
            """SELECT * FROM personal_tasks WHERE user_id=? AND status='pending'
               AND archived_at IS NULL AND (task_id=? OR title=?)
               ORDER BY due_time, task_id LIMIT 50""",
            (user_id, title_or_id, title_or_id)))

    def change_status(self, user_id: str, task_id: str, status: str,
                      now: datetime) -> bool:
        if status not in {"completed", "cancelled"}:
            raise ValueError("unsupported task status")
        stamp = utc_text(now)
        with transaction(self.db):
            changed = self.db.execute("""UPDATE personal_tasks
                SET status=?, completed_at=CASE WHEN ?='completed' THEN ? ELSE NULL END
                WHERE user_id=? AND task_id=? AND status IN ('pending','expired')
                AND archived_at IS NULL""",
                (status, status, stamp, user_id, task_id))
            if changed.rowcount:
                self.db.execute("UPDATE schedules SET enabled=0,updated_at=? WHERE schedule_id=?",
                                (stamp, f"task:{task_id}"))
            return changed.rowcount == 1

    def defer(self, user_id: str, task_id: str, due: datetime,
              timezone_name: str, now: datetime) -> bool:
        if due.tzinfo is None or now.tzinfo is None or due <= now:
            raise ValueError("invalid task deferral")
        due_utc, stamp = utc_text(due), utc_text(now)
        with transaction(self.db):
            schedule_id = f"task:{task_id}"
            if not self.db.execute("SELECT 1 FROM schedules WHERE schedule_id=?", (schedule_id,)).fetchone():
                return False
            if self.db.execute("""SELECT 1 FROM personal_tasks t JOIN personal_tasks other
                ON other.user_id=t.user_id AND other.title=t.title AND other.task_id!=t.task_id
                WHERE t.user_id=? AND t.task_id=? AND other.status='pending' AND other.due_time=?""",
                (user_id, task_id, due_utc)).fetchone():
                return False
            changed = self.db.execute("""UPDATE personal_tasks
                SET status='pending', due_time=?, archived_at=NULL
                WHERE user_id=? AND task_id=?
                AND status IN ('pending','expired') AND archived_at IS NULL""",
                (due_utc, user_id, task_id))
            if changed.rowcount:
                self.db.execute("""UPDATE schedules SET enabled=1, timezone=?,
                    next_run_at=?, updated_at=? WHERE schedule_id=?""",
                    (timezone_name, due_utc, stamp, schedule_id))
            return changed.rowcount == 1
