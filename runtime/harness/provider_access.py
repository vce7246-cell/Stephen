"""Explicit, revocable user permission for a configured personal planning fallback."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

from runtime.database.repositories import transaction


def route_key(client) -> str:
    provider = client.provider
    # A changed credential can select a different account/cost boundary.
    identity = (client.provider_id, client.model_id, provider.endpoint, provider.api_key)
    return sha256("\0".join(identity).encode("utf-8")).hexdigest()


class PlannerFallbackAccess:
    def __init__(self, db):
        self.db = db

    def preview(self, user_ref: str, key: str) -> str:
        code = uuid4().hex[:8]
        now = datetime.now(timezone.utc).isoformat()
        with transaction(self.db):
            self.db.execute(
                """INSERT INTO planner_fallback_access VALUES (?,?,'pending',?,?,NULL)
                   ON CONFLICT(user_ref) DO UPDATE SET route_key=excluded.route_key,
                   status='pending',approval_code=excluded.approval_code,
                   requested_at=excluded.requested_at,approved_at=NULL""",
                (user_ref, key, code, now))
        return code

    def confirm(self, user_ref: str, key: str, code: str) -> bool:
        with transaction(self.db):
            row = self.db.execute(
                "SELECT * FROM planner_fallback_access WHERE user_ref=?",
                (user_ref,)).fetchone()
            if (not row or row["status"] != "pending" or row["route_key"] != key
                    or row["approval_code"] != code or
                    datetime.now(timezone.utc) - datetime.fromisoformat(
                        row["requested_at"]) > timedelta(minutes=10)):
                return False
            self.db.execute(
                "UPDATE planner_fallback_access SET status='active',approval_code=NULL,"
                "approved_at=? WHERE user_ref=?",
                (datetime.now(timezone.utc).isoformat(), user_ref))
        return True

    def active(self, user_ref: str, key: str) -> bool:
        return bool(self.db.execute(
            "SELECT 1 FROM planner_fallback_access WHERE user_ref=? AND route_key=? "
            "AND status='active'", (user_ref, key)).fetchone())

    def disable(self, user_ref: str) -> bool:
        with transaction(self.db):
            changed = self.db.execute(
                "UPDATE planner_fallback_access SET status='disabled',approval_code=NULL "
                "WHERE user_ref=? AND status!='disabled'", (user_ref,))
        return changed.rowcount == 1

    def status(self, user_ref: str, key: str) -> str:
        row = self.db.execute(
            "SELECT route_key,status,requested_at FROM planner_fallback_access WHERE user_ref=?",
            (user_ref,)).fetchone()
        if not row or row["route_key"] != key:
            return "unapproved"
        if (row["status"] == "pending" and datetime.now(timezone.utc) -
                datetime.fromisoformat(row["requested_at"]) > timedelta(minutes=10)):
            return "expired"
        return row["status"]
