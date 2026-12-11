"""Atomic checkpoints for Harness metadata, task state and sanitized trace only."""

import json
import sqlite3
from datetime import datetime, timezone

from runtime.database.repositories import transaction


class HarnessStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    @staticmethod
    def _stamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    def create_session(self, session_id: str, user_ref: str) -> None:
        self.db.execute("INSERT INTO harness_sessions VALUES (?,?,?)",
                        (session_id, user_ref, self._stamp()))

    def session(self, session_id: str):
        return self.db.execute("SELECT * FROM harness_sessions WHERE session_id=?",
                               (session_id,)).fetchone()

    def task(self, task_id: str):
        return self.db.execute("SELECT * FROM harness_tasks WHERE task_id=?",
                               (task_id,)).fetchone()

    def task_by_invocation(self, invocation_id: str):
        return self.db.execute("SELECT * FROM harness_tasks WHERE invocation_id=?",
                               (invocation_id,)).fetchone()

    def trace(self, task_id: str):
        return self.db.execute("SELECT * FROM harness_trace_events WHERE task_id=? ORDER BY sequence",
                               (task_id,)).fetchall()

    def checkpoint(self, task_id: str, session_id: str, invocation_id: str | None,
                   state: str, payload: dict, events=()) -> None:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with transaction(self.db):
            self.db.execute(
                """INSERT INTO harness_tasks (task_id,session_id,invocation_id,state,payload_json,updated_at)
                   VALUES (?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET
                   state=excluded.state,payload_json=excluded.payload_json,updated_at=excluded.updated_at""",
                (task_id, session_id, invocation_id, state, serialized, self._stamp()))
            for event in events:
                self.db.execute(
                    """INSERT INTO harness_trace_events
                       (event_id,task_id,sequence,event_type,at_utc,status,skill,tool_id,call_id,reason_code)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (event.event_id, event.task_id, event.sequence, event.event_type,
                     event.at_utc, event.status, event.skill, event.tool_id,
                     event.call_id, event.reason_code))
