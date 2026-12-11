"""Structured memory repository. Callers must pass the authenticated user reference."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4


CATEGORIES = frozenset({"User", "Preference", "Project", "Decision", "Knowledge", "Task"})


@dataclass(frozen=True)
class Memory:
    memory_id: str
    user_ref: str
    category: str
    key: str
    value: str
    source: str
    created_at: str
    updated_at: str
    status: str


class MemoryStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    @staticmethod
    def _record(row):
        return Memory(**dict(row)) if row else None

    def list(self, user_ref: str, *, category: str | None = None) -> tuple[Memory, ...]:
        if not user_ref:
            raise ValueError("user reference required")
        if category is not None and category not in CATEGORIES:
            raise ValueError("invalid memory category")
        sql = "SELECT * FROM memories WHERE user_ref=? AND status='active'"
        args = [user_ref]
        if category:
            sql += " AND category=?"
            args.append(category)
        return tuple(self._record(row) for row in self.db.execute(
            sql + " ORDER BY updated_at DESC, memory_id", args))

    def get(self, user_ref: str, memory_id: str) -> Memory | None:
        return self._record(self.db.execute(
            "SELECT * FROM memories WHERE user_ref=? AND memory_id=?",
            (user_ref, memory_id)).fetchone())

    def preview_row(self, user_ref: str, memory_id: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT category,key,value,status FROM memories WHERE user_ref=? AND memory_id=?",
            (user_ref, memory_id)).fetchone()

    def control_revision_rows(self, user_ref: str) -> "list[tuple]":
        return [tuple(row) for row in self.db.execute(
            "SELECT memory_id,category,key,value,status,updated_at FROM memories "
            "WHERE user_ref=? ORDER BY memory_id", (user_ref,))]

    def by_key(self, user_ref: str, category: str, key: str) -> Memory | None:
        if category not in CATEGORIES:
            raise ValueError("invalid memory category")
        return self._record(self.db.execute(
            "SELECT * FROM memories WHERE user_ref=? AND category=? AND key=? AND status='active'",
            (user_ref, category, key)).fetchone())

    def save(self, user_ref: str, category: str, key: str, value: str) -> Memory:
        if (not user_ref or category not in CATEGORIES or not key.strip() or not value.strip()
                or len(key) > 80 or len(value) > 300):
            raise ValueError("invalid memory update")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        memory_id = str(uuid4())
        self.db.execute("""INSERT INTO memories
            (memory_id,user_ref,category,key,value,source,created_at,updated_at,status)
            VALUES (?,?,?,?,?,'user_explicit',?,?,'active')
            ON CONFLICT(user_ref,category,key) DO UPDATE SET
                value=excluded.value, updated_at=excluded.updated_at, status='active'""",
            (memory_id, user_ref, category, key.strip(), value.strip(), now, now))
        return self._record(self.db.execute(
            "SELECT * FROM memories WHERE user_ref=? AND category=? AND key=?",
            (user_ref, category, key.strip())).fetchone())

    def delete(self, user_ref: str, memory_id: str) -> bool:
        if not user_ref or not memory_id:
            raise ValueError("user and memory reference required")
        changed = self.db.execute("DELETE FROM memories WHERE user_ref=? AND memory_id=?",
                                  (user_ref, memory_id))
        return changed.rowcount == 1

    def disable(self, user_ref: str, memory_id: str) -> bool:
        if not user_ref or not memory_id:
            raise ValueError("user and memory reference required")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        changed = self.db.execute("""UPDATE memories SET status='disabled', updated_at=?
            WHERE user_ref=? AND memory_id=? AND status='active'""",
            (now, user_ref, memory_id))
        return changed.rowcount == 1
