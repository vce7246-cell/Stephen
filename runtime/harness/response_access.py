"""Explicit consent and default routes for distinct personal model roles."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.database.repositories import transaction


class _ModelChoiceAccess:
    _TABLE = None

    def __init__(self, db):
        self.db = db

    def preview(self, user_ref, key):
        code = uuid4().hex[:8]
        now = datetime.now(timezone.utc).isoformat()
        with transaction(self.db):
            self.db.execute(
                f"""INSERT INTO {self._TABLE}
                VALUES (?,?,'pending',?,?,NULL,'primary')
                ON CONFLICT(user_ref) DO UPDATE SET route_key=excluded.route_key,
                status='pending',approval_code=excluded.approval_code,
                requested_at=excluded.requested_at,approved_at=NULL,default_route='primary'""",
                (user_ref, key, code, now))
        return code

    def confirm(self, user_ref, key, code):
        with transaction(self.db):
            row = self.db.execute(
                f"SELECT * FROM {self._TABLE} WHERE user_ref=?",
                (user_ref,)).fetchone()
            if (not row or row["status"] != "pending" or row["route_key"] != key
                    or row["approval_code"] != code or
                    datetime.now(timezone.utc) - datetime.fromisoformat(
                        row["requested_at"]) > timedelta(minutes=10)):
                return False
            self.db.execute(
                f"UPDATE {self._TABLE} SET status='active',approval_code=NULL,"
                "approved_at=? WHERE user_ref=?",
                (datetime.now(timezone.utc).isoformat(), user_ref))
            return True

    def active(self, user_ref, key):
        return self.db.execute(
            f"SELECT 1 FROM {self._TABLE} WHERE user_ref=? "
            "AND route_key=? AND status='active'", (user_ref, key)).fetchone() is not None

    def default(self, user_ref, key):
        row = self.db.execute(
            f"SELECT route_key,status,default_route FROM {self._TABLE} "
            "WHERE user_ref=?", (user_ref,)).fetchone()
        return ("independent" if row and row["status"] == "active" and
                row["route_key"] == key and row["default_route"] == "independent"
                else "primary")

    def set_default(self, user_ref, key, route):
        if route not in {"primary", "independent"}:
            raise ValueError("unsupported personal model route")
        with transaction(self.db):
            row = self.db.execute(
                f"SELECT route_key,status FROM {self._TABLE} WHERE user_ref=?",
                (user_ref,)).fetchone()
            if route == "independent" and (not row or row["route_key"] != key or
                                           row["status"] != "active"):
                return False
            if not row:
                return route == "primary"
            self.db.execute(
                f"UPDATE {self._TABLE} SET default_route=? WHERE user_ref=?",
                (route, user_ref))
            return True

    def disable(self, user_ref):
        with transaction(self.db):
            result = self.db.execute(
                f"UPDATE {self._TABLE} SET status='disabled',approval_code=NULL,"
                "default_route='primary' WHERE user_ref=? AND status!='disabled'",
                (user_ref,))
            return result.rowcount == 1

    def status(self, user_ref, key):
        row = self.db.execute(
            "SELECT route_key,status,requested_at,default_route "
            f"FROM {self._TABLE} WHERE user_ref=?", (user_ref,)).fetchone()
        if not row or row["route_key"] != key:
            return "unapproved", "primary"
        if (row["status"] == "pending" and datetime.now(timezone.utc) -
                datetime.fromisoformat(row["requested_at"]) > timedelta(minutes=10)):
            return "expired", "primary"
        return row["status"], row["default_route"]


class PersonalResponseAccess(_ModelChoiceAccess):
    _TABLE = "personal_response_model_access"


class PersonalPlanningAccess(_ModelChoiceAccess):
    _TABLE = "personal_planning_model_access"


class PersonalPrimaryAccess(_ModelChoiceAccess):
    _TABLE = 'personal_primary_response_access'
