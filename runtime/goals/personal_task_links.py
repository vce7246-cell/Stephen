"""Explicit links from a Goal to existing personal reminder Tasks."""

import sqlite3
from datetime import datetime, timezone

from runtime.database.repositories import transaction
from runtime.goals.store import GoalStore


class GoalPersonalTaskLinks:
    def __init__(self, db: sqlite3.Connection, goals: GoalStore | None = None):
        self.db = db
        self.goals = goals or GoalStore(db)

    def link(self, user_ref: str, goal_short_id: str, task_id: str,
             relation: str) -> bool:
        if relation not in {"dedicated", "reference"}:
            raise ValueError("个人任务关联类型须为专属或参考。")
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            task = self.db.execute(
                "SELECT * FROM personal_tasks WHERE task_id=? AND user_id=?",
                (task_id, user_ref)).fetchone()
            if (not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"])
                    or not task or task["status"] != "pending"):
                return False
            existing = self.db.execute(
                "SELECT * FROM goal_personal_task_links WHERE task_id=?", (task_id,)).fetchone()
            if existing:
                return (existing["goal_id"] == goal["goal_id"] and
                        existing["user_ref"] == user_ref and existing["relation"] == relation)
            self.db.execute(
                "INSERT INTO goal_personal_task_links(task_id,goal_id,user_ref,relation,linked_at) "
                "VALUES (?,?,?,?,?)",
                (task_id, goal["goal_id"], user_ref, relation,
                 datetime.now(timezone.utc).isoformat()))
            return True

    def list_for_goal(self, user_ref: str, goal_short_id: str):
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return None
        return tuple(self.db.execute(
            "SELECT l.relation,l.necessity,t.task_id,t.title,t.status,t.due_time "
            "FROM goal_personal_task_links l JOIN personal_tasks t ON t.task_id=l.task_id "
            "WHERE l.goal_id=? AND l.user_ref=? ORDER BY l.linked_at,t.task_id",
            (goal["goal_id"], user_ref)))

    def set_necessity(self, user_ref: str, goal_short_id: str, task_id: str,
                      necessity: str) -> bool:
        if necessity not in {"required", "reference"}:
            raise ValueError("任务必要性须为必要或参考。")
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            if not goal or goal["status"] == "terminated" or self.goals.is_completed(goal["goal_id"]):
                return False
            link = self.db.execute(
                "SELECT * FROM goal_personal_task_links WHERE goal_id=? AND user_ref=? AND task_id=?",
                (goal["goal_id"], user_ref, task_id)).fetchone()
            if not link:
                return False
            if link["necessity"] == necessity:
                return True
            self.goals._revise_plan(goal)
            self.db.execute("UPDATE goal_personal_task_links SET necessity=? WHERE task_id=?",
                            (necessity, task_id))
        return True
