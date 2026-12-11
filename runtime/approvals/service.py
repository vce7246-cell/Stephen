"""Persistent, single-use ApprovalRequests; no action execution occurs here."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.database.repositories import transaction


def canonical_arguments(action_name: str, arguments: dict) -> tuple[str, str]:
    if not isinstance(action_name, str) or not action_name or type(arguments) is not dict:
        raise ValueError("invalid action proposal")
    serialized = json.dumps(arguments, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), allow_nan=False)
    if len(serialized.encode("utf-8")) > 4096:
        raise ValueError("approval arguments exceed limit")
    digest = hashlib.sha256((action_name + "\n" + serialized).encode("utf-8")).hexdigest()
    return serialized, digest


@dataclass(frozen=True)
class ActionProposal:
    action_name: str
    arguments: dict
    summary: str

    def __post_init__(self):
        canonical_arguments(self.action_name, self.arguments)
        if not isinstance(self.summary, str) or not 1 <= len(self.summary) <= 500:
            raise ValueError("invalid approval summary")


class ApprovalStore:
    def __init__(self, db, *, ttl_seconds: int = 600,
                 clock=lambda: datetime.now(timezone.utc)):
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise ValueError("approval TTL must be 1-86400 seconds")
        self.db, self.ttl_seconds, self.clock = db, ttl_seconds, clock

    def create(self, user_id: str, session_id: str, task_id: str,
               proposal: ActionProposal):
        arguments_json, digest = canonical_arguments(proposal.action_name, proposal.arguments)
        now = self.clock()
        if now.tzinfo is None:
            raise ValueError("timezone-aware clock required")
        stamp = now.isoformat()
        expires = (now + timedelta(seconds=self.ttl_seconds)).isoformat()
        approval_id = str(uuid4())
        with transaction(self.db):
            self.db.execute(
                """UPDATE approval_requests SET status='rejected',decided_at=?
                   WHERE user_id=? AND session_id=? AND action_name=? AND status='pending'""",
                (stamp, user_id, session_id, proposal.action_name))
            self.db.execute(
                """INSERT INTO approval_requests
                   (approval_id,user_id,session_id,task_id,action_name,arguments_json,
                    arguments_hash,summary,status,execution_status,created_at,expires_at)
                   VALUES (?,?,?,?,?,?,?,?,'pending','not_started',?,?)""",
                (approval_id, user_id, session_id, task_id, proposal.action_name,
                 arguments_json, digest, proposal.summary, stamp, expires))
        return self.get(approval_id)

    def get(self, approval_id: str):
        return self.db.execute("SELECT * FROM approval_requests WHERE approval_id=?",
                               (approval_id,)).fetchone()

    def pending(self, user_id: str, session_id: str):
        stamp = self.clock().isoformat()
        with transaction(self.db):
            self.db.execute(
                """UPDATE approval_requests SET status='expired',decided_at=?
                   WHERE user_id=? AND session_id=? AND status='pending' AND expires_at<=?""",
                (stamp, user_id, session_id, stamp))
        return self.db.execute(
            """SELECT * FROM approval_requests WHERE user_id=? AND session_id=?
               AND status='pending' ORDER BY created_at,approval_id""",
            (user_id, session_id)).fetchall()

    def had_expired(self, user_id: str, session_id: str) -> bool:
        latest = self.db.execute(
            """SELECT status FROM approval_requests WHERE user_id=? AND session_id=?
               ORDER BY created_at DESC,rowid DESC LIMIT 1""",
            (user_id, session_id)).fetchone()
        return latest is not None and latest["status"] == "expired"

    def decide(self, approval_id: str, status: str) -> bool:
        if status not in {"approved", "rejected"}:
            raise ValueError("unsupported decision")
        stamp = self.clock().isoformat()
        with transaction(self.db):
            return self.db.execute(
                """UPDATE approval_requests SET status=?,decided_at=?
                   WHERE approval_id=? AND status='pending' AND expires_at>?""",
                (status, stamp, approval_id, stamp)).rowcount == 1

    def start_execution(self, approval_id: str) -> bool:
        stamp = self.clock().isoformat()
        with transaction(self.db):
            return self.db.execute(
                """UPDATE approval_requests SET execution_status='inflight',execution_started_at=?
                   WHERE approval_id=? AND status='approved' AND execution_status='not_started'""",
                (stamp, approval_id)).rowcount == 1

    def finish_execution(self, approval_id: str, status: str) -> None:
        if status not in {"completed", "unknown", "denied"}:
            raise ValueError("invalid execution status")
        with transaction(self.db):
            changed = self.db.execute(
                """UPDATE approval_requests SET execution_status=?,execution_finished_at=?
                   WHERE approval_id=? AND execution_status='inflight'""",
                (status, self.clock().isoformat(), approval_id)).rowcount
            if changed != 1:
                raise ValueError("approval execution not inflight")
